"""
tests/test_sleeve_and_ui_smoke.py
Offline unit & Streamlit smoke tests for Milestone 4:
1. Signal source & horizon tagging across PaperTradingEngine + rolling per-sleeve metrics net of TCA v2 + "Insufficient sample" guard
2. Shadow-mode sleeve logging via load_shadow_trades() without mutating Meridian cash/positions or calling Alpaca
3. Dual-desk EOD audit report (Recon Diff ($), Dual-Desk Exposure, TCA/Drift, Attribution, Top Winners/Losers) + CLI
4. Headless Streamlit boot & render_desk_v2_tab() smoke test with BOTH empty journal/ and populated sample data
"""

from __future__ import annotations

import datetime
import json
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from data.storage import SQLiteStorage
from tools.auto_portfolio_manager import AutoPilotConfig, AutoPortfolioManager
from tools.chart_strategy_engine import TradeSetup, _execute_paper_bracket_order
from tools.desk_config import DeskV2Config, SleeveConfig
from tools.desk_data_loader import load_shadow_trades
from tools.eod_report import compute_equity_reconciliation, generate_eod_report
from tools.paper_trading import PaperTradingEngine
from tools.sleeve_tracker import ShadowSleeveEngine, compute_sleeve_attribution, resolve_signal_source_and_horizon
from views.desk_v2_tab import render_desk_v2_tab

ET_TZ = ZoneInfo("America/New_York")


def _make_trend_df(n: int = 90, start: float = 100.0, drift: float = 0.010, vol: float = 0.008, seed: int = 99) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.date_range(end=pd.Timestamp.today(), periods=n, freq="B")
    closes = [start]
    for _ in range(n - 1):
        closes.append(max(1.0, closes[-1] * (1.0 + drift + rng.normal(0.0, vol))))
    c_arr = np.array(closes)
    return pd.DataFrame(
        {
            "Open": c_arr * 0.998,
            "High": c_arr * 1.01,
            "Low": c_arr * 0.99,
            "Close": c_arr,
            "Volume": np.full(n, 2_500_000.0),
        },
        index=dates,
    )


def test_sleeve_attribution_metrics_net_of_tca_and_insufficient_sample_guard(tmp_path):
    pf_path = tmp_path / "pf.json"
    pe = PaperTradingEngine(
        portfolio_file=str(pf_path),
        initial_capital=200_000.0,
        enforce_journal_gate=False,
        real_brokerage_mode=True,
    )
    ok, _, pos = pe.execute_trade(
        symbol="NVDA",
        asset_class="Equities",
        side="BUY",
        quantity=50.0,
        price=100.0,
        strategy_type="ORB Momentum",
        signal_source="day-trader-skill ORB",
        horizon="intraday",
        queue_if_closed=False,
    )
    assert ok is True
    assert pos["signal_source"] == "day-trader-skill ORB"
    assert pos["horizon"] == "intraday"

    ok_c, _, closed = pe.close_position(pos["position_id"], exit_price=110.0, reason="TAKE_PROFIT")
    assert ok_c is True
    assert closed["signal_source"] == "day-trader-skill ORB"
    assert closed["horizon"] == "intraday"

    # Below minimum threshold (3 closed trades) -> Sharpe/Sortino cleanly return "Insufficient sample"
    small_closed = [
        closed,
        {
            "symbol": "MU",
            "signal_source": "Meridian Auto-Pilot",
            "horizon": "swing",
            "gross_realized_pnl": 500.0,
            "entry_tca_friction_usd": 12.0,
            "exit_tca_friction_usd": 13.0,
            "net_realized_pnl": 475.0,
            "closed_at": "2026-12-15T15:00:00+00:00",
        },
        {
            "symbol": "LEGACY",
            "strategy_type": "Unknown Custom Alpha",
            "net_realized_pnl": -150.0,
            "closed_at": "2026-12-15T15:10:00+00:00",
        },
    ]
    small_attr = compute_sleeve_attribution(closed_trades=small_closed, min_trades_for_stats=10)
    by_src = {r["signal_source"]: r for r in small_attr["rows"]}

    assert by_src["day-trader-skill ORB"]["sharpe"] == "Insufficient sample"
    assert by_src["day-trader-skill ORB"]["sortino"] == "Insufficient sample"
    assert by_src["day-trader-skill ORB"]["tca_drag_usd"] > 0.0
    assert by_src["Meridian Auto-Pilot"]["tca_drag_usd"] == pytest.approx(25.0)
    assert by_src["Meridian Auto-Pilot"]["net_pnl_usd"] == pytest.approx(475.0)
    assert "Unattributed" in by_src

    # Above threshold (12 closed trades) -> numeric finite Sharpe/Sortino computed
    many_trades = [
        {
            "symbol": f"SYM{i}",
            "signal_source": "ChartEngine",
            "horizon": "swing",
            "gross_realized_pnl": 350.0 if i % 3 != 0 else -150.0,
            "entry_tca_friction_usd": 5.0,
            "exit_tca_friction_usd": 5.0,
            "net_realized_pnl": 340.0 if i % 3 != 0 else -160.0,
            "closed_at": f"2026-12-{(i % 20) + 1:02d}T15:00:00+00:00",
        }
        for i in range(12)
    ]
    large_attr = compute_sleeve_attribution(closed_trades=many_trades, min_trades_for_stats=10)
    chart_row = next(r for r in large_attr["rows"] if r["signal_source"] == "ChartEngine")
    assert isinstance(chart_row["sharpe"], float)
    assert isinstance(chart_row["sortino"], float)
    assert chart_row["profit_factor"] > 1.0
    assert chart_row["tca_drag_usd"] == pytest.approx(120.0)
    assert resolve_signal_source_and_horizon("Standard")[0] == "Manual"


def test_shadow_mode_logs_hypothetical_trades_without_touching_capital_or_alpaca(tmp_path, monkeypatch):
    j_dir = tmp_path / "journal"
    j_dir.mkdir(parents=True)
    pf_path = j_dir / "paper_portfolio.json"
    shadow_log = j_dir / "shadow_trades.jsonl"

    pe = PaperTradingEngine(portfolio_file=str(pf_path), initial_capital=250_000.0, enforce_journal_gate=False)
    desk_cfg = DeskV2Config(
        enable_shadow_mode=True,
        sleeves={
            "Meridian Auto-Pilot": SleeveConfig(mode="shadow", horizon="swing", enabled=True),
            "ChartEngine": SleeveConfig(mode="shadow", horizon="swing", enabled=True),
            "day-trader-skill ORB": SleeveConfig(mode="live", horizon="intraday", enabled=True),
            "Manual": SleeveConfig(mode="live", horizon="swing", enabled=True),
        },
    )

    alpaca_called = {"n": 0}
    monkeypatch.setattr(
        AutoPortfolioManager,
        "_mirror_open_to_alpaca",
        staticmethod(lambda *a, **kw: alpaca_called.__setitem__("n", alpaca_called["n"] + 1) or (True, "should_not_run")),
    )

    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "ap_cfg.json"),
        state_path=str(tmp_path / "ap_state.json"),
        log_path=str(tmp_path / "ap_log.jsonl"),
        desk_v2_config=desk_cfg,
        shadow_trades_log_path=str(shadow_log),
    )
    mgr.update_config(AutoPilotConfig(
        enabled=True,
        allow_after_hours_paper=True,
        auto_deploy_cash=True,
        cash_reserve_usd=50_000.0,
        min_deploy_buffer_usd=25_000.0,
    ))

    nvda_df = _make_trend_df(90, start=100.0, drift=0.010, vol=0.008, seed=99)
    res = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"NVDA": float(nvda_df["Close"].iloc[-1])},
        intraday_ohlcv_override={"NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
        now_et_override=datetime.datetime(2026, 12, 15, 11, 0, tzinfo=ET_TZ),
    )

    shadow_acts = [a for a in res["actions_taken"] if a.get("action") == "SHADOW_OPEN"]
    assert len(shadow_acts) == 1
    assert shadow_acts[0]["signal_source"] == "Meridian Auto-Pilot"
    assert pe.load_portfolio()["cash_balance"] == pytest.approx(250_000.0)
    assert pe.load_portfolio()["positions"] == []
    assert alpaca_called["n"] == 0

    # Simulate shadow exit and verify ChartEngine shadow path too
    s_eng = ShadowSleeveEngine(config=desk_cfg, shadow_log_path=shadow_log)
    s_close = s_eng.log_hypothetical_close(
        open_record=shadow_acts[0]["shadow_record"],
        exit_price=shadow_acts[0]["shadow_record"]["benchmark_entry_price"] * 1.04,
        close_reason="SHADOW_TARGET",
    )
    assert s_close["net_realized_pnl"] > 0.0

    # ChartEngine in shadow mode via _execute_paper_bracket_order
    storage = SQLiteStorage(db_path=tmp_path / "test.db", tenant_id="shadow_t")
    setup = TradeSetup(
        symbol="MSFT",
        timeframe="1h",
        strategy_id="ema_pullback_continuation",
        side="BUY",
        entry_price=400.0,
        stop_loss=388.0,
        take_profit=424.0,
        risk_reward_ratio=2.0,
        position_size_shares=15,
        confidence=78.0,
        rationale="EMA pullback continuation verified on 1h chart.",
    )
    ok_ce, msg_ce, meta_ce = _execute_paper_bracket_order(
        setup,
        paper_engine=pe,
        storage=storage,
        desk_v2_config=desk_cfg,
        shadow_log_path=shadow_log,
    )
    assert ok_ce is True
    assert meta_ce["shadow"] is True
    assert "SHADOW_OPEN" in msg_ce
    assert pe.load_portfolio()["positions"] == []

    loaded_shadows = load_shadow_trades(journal_dir=j_dir)
    assert len(loaded_shadows) == 3
    assert any(s["symbol"] == "MSFT" and s["signal_source"] == "ChartEngine" for s in loaded_shadows)

    # Confirm attribution aggregates closed shadow trade separately from live
    attr = compute_sleeve_attribution(closed_trades=[], shadow_trades=loaded_shadows, config=desk_cfg)
    assert attr["summary"]["shadow_trades"] == 1
    assert attr["summary"]["shadow_net_pnl_usd"] > 0.0


def test_eod_report_dual_desk_recon_diff_exposure_and_cli(tmp_path):
    j_dir = tmp_path / "journal"
    j_dir.mkdir(parents=True)
    out_dir = tmp_path / "reports"
    pf_path = j_dir / "paper_portfolio.json"

    pe = PaperTradingEngine(
        portfolio_file=str(pf_path),
        initial_capital=100_000.0,
        enforce_journal_gate=False,
        real_brokerage_mode=True,
    )
    ok1, _, p1 = pe.execute_trade("NVDA", "Equities", "BUY", quantity=40.0, price=150.0, signal_source="ChartEngine", horizon="swing", queue_if_closed=False)
    ok2, _, p2 = pe.execute_trade("JPM", "Equities", "SELL", quantity=20.0, price=200.0, signal_source="Meridian Auto-Pilot", horizon="swing", queue_if_closed=False)
    assert ok1 and ok2
    pe.close_position(p1["position_id"], exit_price=160.0, reason="TAKE_PROFIT")
    pf_state = pe.mark_to_market(quotes={"JPM": 195.0})

    alpaca_acct = {"equity_usd": 100_450.0, "last_equity_usd": 100_000.0, "realized_pl": 300.0, "fees_usd": 0.0}
    alpaca_pos = [{"symbol": "NVDA", "qty": "40", "current_price": 155.0, "market_value": 6200.0, "unrealized_pl": 150.0}]

    report = generate_eod_report(
        report_date="2026-12-15",
        journal_dir=j_dir,
        output_dir=out_dir,
        portfolio_state=pf_state,
        alpaca_account=alpaca_acct,
        alpaca_positions=alpaca_pos,
        persist=True,
    )
    recons = {r["desk"]: r for r in report["reconciliation"]}
    exps = {e["desk"]: e for e in report["exposure"]}

    assert set(recons.keys()) == {"Alpaca Paper", "Meridian Paper Desk"}
    assert set(exps.keys()) == {"Alpaca Paper", "Meridian Paper Desk"}
    assert recons["Meridian Paper Desk"]["recon_diff_usd"] == pytest.approx(0.0, abs=0.05)
    assert recons["Meridian Paper Desk"]["recon_ok"] is True
    assert recons["Alpaca Paper"]["recon_diff_usd"] == pytest.approx(0.0, abs=0.05)
    assert exps["Meridian Paper Desk"]["short_usd"] > 0.0
    assert exps["Alpaca Paper"]["long_usd"] == pytest.approx(6200.0)
    assert "Recon Diff ($)" in report["markdown"]
    assert Path(report["markdown_path"]).is_file()
    assert Path(report["json_path"]).is_file()

    # Reconciliation break check (> $0.05 gap flagged)
    broken = compute_equity_reconciliation(
        desk_name="Alpaca Paper",
        start_equity=100_000.0,
        realized_pnl=200.0,
        unrealized_pnl=50.0,
        fees_tca_usd=10.0,
        current_equity=100_250.0,  # $10 mismatch
    )
    assert broken["recon_diff_usd"] == pytest.approx(10.0)
    assert broken["recon_ok"] is False
    assert broken["status"] == "RECON_BREAK"

    # CLI execution (`python -m tools.eod_report`)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "tools.eod_report",
            "--date",
            "2026-12-15",
            "--journal-dir",
            str(j_dir),
            "--output-dir",
            str(out_dir),
            "--skip-alpaca",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, (
        f"tools.eod_report CLI failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    assert "EOD report written" in proc.stdout


def test_streamlit_desk_v2_boot_smoke_empty_and_populated(tmp_path):
    from streamlit.testing.v1 import AppTest

    # 1. Direct render_desk_v2_tab() with EMPTY nonexistent journal/
    empty_j = tmp_path / "empty_journal"
    empty_storage = SQLiteStorage(db_path=tmp_path / "empty.db", tenant_id="smoke_empty")
    res_empty = render_desk_v2_tab(journal_dir=empty_j, storage=empty_storage, key_prefix="smoke_empty")
    assert res_empty["rendered"] is True
    assert res_empty["has_runtime_data"] is False
    assert not empty_j.exists()

    # 2. Direct render_desk_v2_tab() with POPULATED journal/
    pop_j = tmp_path / "pop_journal"
    pop_j.mkdir(parents=True)
    drift_dir = pop_j / "drift_summaries"
    drift_dir.mkdir()
    pe = PaperTradingEngine(portfolio_file=str(pop_j / "paper_portfolio.json"), initial_capital=150_000.0, enforce_journal_gate=False)
    ok, _, pos = pe.execute_trade("AAPL", "Equities", "BUY", quantity=50.0, price=200.0, signal_source="ChartEngine", horizon="swing")
    assert ok is True
    pe.close_position(pos["position_id"], exit_price=210.0, reason="TAKE_PROFIT")
    (drift_dir / "2026-12-15.json").write_text(
        json.dumps({"session_date": "2026-12-15", "paired_count": 2, "mean_slippage_bps": 1.8, "mean_latency_seconds": 0.9, "total_pnl_divergence_usd": -4.2}),
        encoding="utf-8",
    )
    (pop_j / "blocked_trades.jsonl").write_text(
        json.dumps({"symbol": "PLUG", "side": "SELL", "rule": "MIN_SHORT_PRICE_FILTER", "rejection_reason": "price < $10"}) + "\n",
        encoding="utf-8",
    )
    res_pop = render_desk_v2_tab(journal_dir=pop_j, storage=empty_storage, key_prefix="smoke_pop")
    assert res_pop["rendered"] is True
    assert res_pop["has_runtime_data"] is True

    # 3. Full headless Streamlit AppTest boot of dashboard.py & switching to "Desk Risk & Attribution (V2)"
    # Reset any bare-mode form state leaked by earlier `from dashboard import ...` calls in the same pytest process
    import streamlit as st
    for dg in (getattr(st, "sidebar", None), getattr(st, "_main", None)):
        if dg is not None and hasattr(dg, "_form_data"):
            dg._form_data = None

    dash_path = str(Path(__file__).resolve().parent.parent / "dashboard.py")
    at = AppTest.from_file(dash_path, default_timeout=60)
    at.run()
    assert not at.exception
    at.sidebar.radio[0].set_value("Desk Risk & Attribution (V2)").run()
    assert not at.exception
    assert any("Desk Risk & Attribution (V2)" in h.value for h in list(at.header) + list(at.markdown))
    # Also verify "My Portfolio & Positions" route works with the new subtab cleanly
    at.sidebar.radio[0].set_value("My Portfolio & Positions").run()
    assert not at.exception
