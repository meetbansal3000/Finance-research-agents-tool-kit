"""
tests/test_chaos_recovery.py
Milestone 5 Chaos, Recovery, Replay Harness, and Promotion Scorecard Stress Suite:
1. Daemon kill/restart mid-position preserves trade_uuid, prunes stale bare POS_xxxx HWMs, & avoids duplicate lots
2. Concurrent duplicate signal race ("ACI") books strictly one lot without corrupting JSON
3. WebSocket disconnect & Alpaca broker error degrade gracefully while preserving stop tracking
4. Intraday -2.0% drawdown kill-switch halts new entries while allowing stops & EOD_FLATTEN exits
5. Mixed Long + Short MTM reconciliation stays within $0.05 (Recon Diff) under TCA v2
6. Synthetic PPI macro-day replay & 20-day promotion scorecard (IN_PROGRESS / READY / BLOCKED)
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from scripts.fast_risk_daemon import run_daemon_iteration
from scripts.replay_harness import run_replay
from tools.auto_portfolio_manager import (
    AutoPilotConfig,
    AutoPortfolioManager,
    load_auto_pilot_state,
    save_auto_pilot_state,
)
from tools.desk_config import DeskV2Config
from tools.drift_monitor import DriftMonitor
from tools.eod_report import generate_eod_report
from tools.eod_report import main as eod_main
from tools.paper_trading import PaperTradingEngine
from tools.promotion_scorecard import evaluate_promotion_scorecard, save_promotion_scorecard
from scripts.replay_harness import main as replay_main

ET_TZ = ZoneInfo("America/New_York")


def _make_ohlcv(n: int = 80, start: float = 100.0, drift: float = 0.008, vol: float = 0.008, seed: int = 21) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.date_range(end=pd.Timestamp.today(), periods=n, freq="B")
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
        index=idx,
    )


def test_chaos_daemon_kill_restart_preserves_uuids_hwms_and_no_duplicates(tmp_path, monkeypatch):
    j_dir = tmp_path / "journal"
    j_dir.mkdir(parents=True)
    pf_path = j_dir / "paper_portfolio.json"
    cfg_path = j_dir / "ap_config.json"
    state_path = j_dir / "ap_state.json"
    log_path = j_dir / "ap_log.jsonl"
    status_path = j_dir / "fast_daemon_status.json"

    pe1 = PaperTradingEngine(portfolio_file=str(pf_path), initial_capital=250_000.0, enforce_journal_gate=False)
    ok_l, _, pos_long = pe1.execute_trade("NVDA", "Equities", "BUY", quantity=50.0, price=150.0, queue_if_closed=False)
    ok_s, _, pos_short = pe1.execute_trade("JPM", "Equities", "SELL", quantity=25.0, price=200.0, queue_if_closed=False)
    assert ok_l and ok_s

    mgr1 = AutoPortfolioManager(
        engine=pe1,
        config_path=str(cfg_path),
        state_path=str(state_path),
        log_path=str(log_path),
    )
    mgr1.update_config(AutoPilotConfig(enabled=True, allow_after_hours_paper=True, auto_deploy_cash=False))
    now_et = datetime.datetime(2026, 12, 15, 11, 0, tzinfo=ET_TZ)

    # Tick once on NVDA rally (+6%) + seed a stale bare POS_0099 key and daily entry tracker before simulated kill
    r1 = mgr1.run_fast_tick(execute_trades=True, force_after_hours=True, quotes_override={"NVDA": 159.0, "JPM": 198.0}, now_et_override=now_et)
    assert r1["open_positions"] == 2

    raw_state = load_auto_pilot_state(str(state_path))
    raw_state["high_water_marks"]["POS_0001"] = 99.0  # Stale bare key should be pruned on restart
    raw_state["high_water_marks"]["POS_0099"] = 45.0
    raw_state["symbol_daily_entries"] = {"2026-12-15": {"NVDA": 2}}
    save_auto_pilot_state(raw_state, str(state_path))

    # Simulate abrupt process kill & fresh restart from disk ONLY (pin offline spot quotes)
    monkeypatch.setattr(
        AutoPortfolioManager,
        "fetch_fast_spots",
        staticmethod(lambda syms: {"NVDA": 159.0, "JPM": 198.0}),
    )
    pe2 = PaperTradingEngine(portfolio_file=str(pf_path), initial_capital=250_000.0, enforce_journal_gate=False)
    mgr2 = AutoPortfolioManager(
        engine=pe2,
        config_path=str(cfg_path),
        state_path=str(state_path),
        log_path=str(log_path),
    )

    reloaded_state = load_auto_pilot_state(str(state_path))
    assert "POS_0001" not in reloaded_state["high_water_marks"]
    assert "POS_0099" not in reloaded_state["high_water_marks"]
    assert pos_long["trade_uuid"] in reloaded_state["high_water_marks"]
    assert reloaded_state["high_water_marks"][pos_long["trade_uuid"]] == pytest.approx(6.0, abs=0.2)
    assert reloaded_state["symbol_daily_entries"]["2026-12-15"]["NVDA"] == 2

    # Run a daemon iteration after restart -> must NOT duplicate open positions
    step = run_daemon_iteration(
        mgr=mgr2,
        last_slow_ts=1e12,  # Skip network slow scan; exercise fast tick path cleanly
        ticks_count=1,
        started_at=now_et.isoformat(),
        status_path=str(status_path),
        force_slow=False,
    )
    assert step["status"]["ticks"] == 2
    pf_after = pe2.load_portfolio()
    assert len(pf_after["positions"]) == 2
    assert {p["trade_uuid"] for p in pf_after["positions"]} == {pos_long["trade_uuid"], pos_short["trade_uuid"]}


def test_chaos_concurrent_duplicate_signal_race_books_single_lot(tmp_path):
    pf_path = tmp_path / "race_pf.json"
    pe = PaperTradingEngine(portfolio_file=str(pf_path), initial_capital=500_000.0, enforce_journal_gate=False)

    def _fire_entry(idx: int):
        return pe.execute_trade(
            symbol="ACI",
            asset_class="Equities",
            side="BUY",
            quantity=100.0,
            price=20.0,
            strategy_type=f"Concurrent Race #{idx}",
            queue_if_closed=False,
            allow_duplicate_symbol=False,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_fire_entry, range(8)))

    successes = [r for r in results if r[0] is True]
    rejections = [r for r in results if r[0] is False]
    assert len(successes) == 1
    assert len(rejections) == 7
    assert all("Duplicate" in r[1] for r in rejections)

    parsed = json.loads(pf_path.read_text(encoding="utf-8"))
    assert len(parsed["positions"]) == 1
    assert parsed["positions"][0]["symbol"] == "ACI"


def test_chaos_websocket_disconnect_and_broker_error_degrade_safely(tmp_path, monkeypatch):
    pf_path = tmp_path / "ws_pf.json"
    pe = PaperTradingEngine(portfolio_file=str(pf_path), initial_capital=200_000.0, enforce_journal_gate=False)
    ok, _, pos = pe.execute_trade("MSFT", "Equities", "BUY", quantity=50.0, price=400.0, queue_if_closed=False)
    assert ok is True

    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "cfg.json"),
        state_path=str(tmp_path / "state.json"),
        log_path=str(tmp_path / "log.jsonl"),
    )
    mgr.update_config(AutoPilotConfig(enabled=True, allow_after_hours_paper=True, auto_deploy_cash=False))

    # Simulate WS disconnect + fetch_fast_spots + yfinance outage -> falls back to last known mark ($400)
    monkeypatch.setattr(AutoPortfolioManager, "fetch_fast_spots", staticmethod(lambda syms: {}))
    monkeypatch.setattr(pe, "_batch_fetch_live_quotes", lambda positions, open_orders=None: {})
    monkeypatch.setattr(pe, "_resolve_position_live_price", lambda pos, provided_quotes: float(pos.get("current_price") or pos.get("entry_price") or 0.0))
    tick = mgr.run_fast_tick(execute_trades=True, force_after_hours=True)
    assert tick["open_positions"] == 1
    assert tick["total_equity"] == pytest.approx(200_000.0, abs=50.0)

    # Simulate Alpaca broker HTTP/connection error in mirroring -> safe (False, msg) without raising
    class _BrokenBroker:
        is_configured = True

        @staticmethod
        def _normalize_alpaca_symbol(symbol: str) -> str:
            return symbol.upper()

        def get_positions(self):
            raise ConnectionError("Alpaca endpoint unreachable")

        def get_orders(self, status="open"):
            return []

    ok_open, msg_open = AutoPortfolioManager._mirror_open_to_alpaca(
        symbol="MSFT",
        side="BUY",
        spot_price=400.0,
        stop_loss_price=380.0,
        take_profit_price=440.0,
        cfg=AutoPilotConfig(),
        broker=_BrokenBroker(),
    )
    ok_close, msg_close = AutoPortfolioManager._mirror_close_to_alpaca("MSFT", broker=_BrokenBroker())
    assert ok_open is False and "mirror error" in msg_open.lower()
    assert ok_close is False and "close mirror error" in msg_close.lower()


def test_chaos_intraday_drawdown_kill_switch_and_eod_flatten(tmp_path):
    now_et = datetime.datetime(2026, 12, 15, 11, 30, tzinfo=ET_TZ)
    alerts = []

    class _MockDispatcher:
        def dispatch_risk_alert(self, **kwargs):
            alerts.append(kwargs)
            return {"status": "DISPATCHED"}

    pf_path = tmp_path / "cb_pf.json"
    pe = PaperTradingEngine(portfolio_file=str(pf_path), initial_capital=200_000.0, enforce_journal_gate=False)
    pe.execute_trade("MSFT", "Equities", "BUY", quantity=250.0, price=200.0, queue_if_closed=False)
    pe.execute_trade("AAPL", "Equities", "BUY", quantity=50.0, price=200.0, queue_if_closed=False)

    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "cfg.json"),
        state_path=str(tmp_path / "state.json"),
        log_path=str(tmp_path / "log.jsonl"),
        blocked_trades_log_path=str(tmp_path / "blocked.jsonl"),
        alert_dispatcher=_MockDispatcher(),
    )
    mgr.update_config(AutoPilotConfig(
        enabled=True,
        allow_after_hours_paper=True,
        auto_deploy_cash=True,
        equity_stop_loss_pct=12.0,
        cash_reserve_usd=20_000.0,
        min_deploy_buffer_usd=5_000.0,
    ))

    nvda_df = _make_ohlcv(90, start=100.0, drift=0.010, vol=0.008, seed=99)
    flat_df = _make_ohlcv(60, start=200.0, drift=0.0, vol=0.004, seed=7)
    drop_df = _make_ohlcv(60, start=200.0, drift=-0.006, vol=0.010, seed=5)

    # MSFT plunges -16% (-$8,000 realized on $200k = -4.0% <= -2.0% kill-switch)
    res = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"MSFT": 168.0, "AAPL": 200.0, "NVDA": float(nvda_df["Close"].iloc[-1])},
        intraday_ohlcv_override={"MSFT": drop_df, "AAPL": flat_df, "NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
        now_et_override=now_et,
    )
    assert res["circuit_breaker_tripped"] is True
    assert len(alerts) == 1 and alerts[0]["severity"] == "CRITICAL"
    assert any(a["action"] == "CLOSE" and a["symbol"] == "MSFT" for a in res["actions_taken"])
    assert [a for a in res["actions_taken"] if a["action"] == "OPEN_LONG"] == []

    # Verify remaining open AAPL position can still execute EOD_FLATTEN exit cleanly
    for p in list(pe.load_portfolio().get("positions", [])):
        ok_f, _, _ = pe.close_position(p["position_id"], exit_price=200.0, reason="EOD_FLATTEN")
        assert ok_f is True
    assert pe.load_portfolio()["positions"] == []


def test_chaos_mixed_long_short_mtm_recon_diff_within_nickel(tmp_path):
    pf_path = tmp_path / "recon_pf.json"
    pe = PaperTradingEngine(
        portfolio_file=str(pf_path),
        initial_capital=250_000.0,
        enforce_journal_gate=False,
        real_brokerage_mode=True,
    )
    _, _, p_nvda = pe.execute_trade("NVDA", "Equities", "BUY", quantity=80.0, price=150.0, queue_if_closed=False)
    _, _, p_aapl = pe.execute_trade("AAPL", "Equities", "BUY", quantity=50.0, price=220.0, queue_if_closed=False)
    _, _, p_jpm = pe.execute_trade("JPM", "Equities", "SELL", quantity=40.0, price=210.0, queue_if_closed=False)
    _, _, p_orcl = pe.execute_trade("ORCL", "Equities", "SELL", quantity=60.0, price=180.0, queue_if_closed=False)

    # Close one long & one short, keep mixed long + short open across MTM price swings
    pe.close_position(p_nvda["position_id"], exit_price=156.5, reason="TAKE_PROFIT")
    pe.close_position(p_orcl["position_id"], exit_price=184.2, reason="STOP_LOSS")
    pf_state = pe.mark_to_market(quotes={"AAPL": 226.4, "JPM": 199.8})
    assert {p["symbol"] for p in pf_state["positions"]} == {"AAPL", "JPM"}
    assert p_aapl and p_jpm

    eod = generate_eod_report(
        report_date="2026-12-15",
        journal_dir=tmp_path,
        portfolio_state=pf_state,
        skip_alpaca_api=True,
        persist=False,
    )
    m_recon = next(r for r in eod["reconciliation"] if r["desk"] == "Meridian Paper Desk")
    assert m_recon["recon_ok"] is True
    assert abs(m_recon["recon_diff_usd"]) <= 0.05


def test_replay_harness_synthetic_ppi_and_promotion_scorecard(tmp_path):
    # 1. Offline PPI whipsaw macro-day replay
    replay = run_replay(fixture="synthetic_ppi", initial_capital=200_000.0)
    assert replay["bars_replayed"] >= 5
    assert replay["total_trades"] >= 1
    assert replay["blocked_trades_count"] >= 1
    assert replay["filtered_iex_quotes"] >= 1
    assert replay["eod_cutoff_enforced"] is True
    assert replay["recon_ok"] is True

    # 2. Scorecard on empty journal -> IN_PROGRESS
    cfg = DeskV2Config()
    empty_sc = evaluate_promotion_scorecard(
        journal_dir=tmp_path / "no_journal",
        reports_dir=tmp_path / "no_reports",
        config=cfg,
    )
    assert empty_sc["status"] == "IN_PROGRESS"
    assert empty_sc["trading_days_completed"] == 0
    assert empty_sc["all_gates_passed"] is False

    # 3. Scorecard across 20 clean trading days -> READY
    dates = [f"2026-11-{d:02d}" for d in range(1, 21)]
    audits = [
        {
            "report_date": d,
            "has_recon_break": False,
            "reconciliation": [
                {"desk": "Meridian Paper Desk", "available": True, "recon_ok": True, "recon_diff_usd": 0.0, "net_day_pct": 0.4},
            ],
        }
        for d in dates
    ]
    drifts = [{"session_date": d, "paired_count": 3, "mean_slippage_bps": 4.2} for d in dates]
    trades = [
        {
            "symbol": "NVDA" if i % 2 == 0 else "JPM",
            "signal_source": "ChartEngine",
            "horizon": "swing",
            "net_realized_pnl": 450.0 if i % 3 != 0 else -180.0,
            "closed_at": f"{dates[i % 20]}T14:00:00+00:00",
        }
        for i in range(30)
    ]
    ready_sc = evaluate_promotion_scorecard(
        journal_dir=tmp_path,
        reports_dir=tmp_path,
        config=cfg,
        portfolio_state={"initial_cash": 200_000.0, "positions": [], "closed_trades": trades},
        drift_summaries=drifts,
        eod_audits=audits,
        blocked_trades=[],
        verification_suite_passed=True,
    )
    assert ready_sc["status"] == "READY"
    assert ready_sc["all_gates_passed"] is True
    assert ready_sc["trading_days_completed"] == 20

    saved = save_promotion_scorecard(ready_sc, scorecard_path=tmp_path / "promotion_scorecard.json")
    assert saved.is_file()

    # 4. Unresolved RECON_BREAK -> BLOCKED
    bad_audits = list(audits)
    bad_audits[0] = {
        "report_date": dates[0],
        "has_recon_break": True,
        "reconciliation": [{"desk": "Meridian Paper Desk", "available": True, "recon_ok": False, "recon_diff_usd": 12.50, "net_day_pct": 0.1}],
    }
    blocked_sc = evaluate_promotion_scorecard(
        journal_dir=tmp_path,
        reports_dir=tmp_path,
        config=cfg,
        portfolio_state={"initial_cash": 200_000.0, "positions": [], "closed_trades": trades},
        drift_summaries=drifts,
        eod_audits=bad_audits,
        blocked_trades=[],
        verification_suite_passed=True,
    )
    assert blocked_sc["status"] == "BLOCKED"
    assert blocked_sc["all_gates_passed"] is False


def test_security_path_traversal_guards(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="Invalid report_date"):
        generate_eod_report(
            report_date="../../evil",
            journal_dir=tmp_path,
            output_dir=tmp_path,
            skip_alpaca_api=True,
            persist=True,
        )

    dm = DriftMonitor(drift_dir=tmp_path / "drift")
    with pytest.raises(ValueError, match="Invalid session_date"):
        dm.save_daily_summary({"session_date": "../evil"}, session_date="../evil")

    with pytest.raises(ValueError, match="null byte"):
        save_promotion_scorecard({"status": "READY"}, scorecard_path=str(tmp_path / "bad\x00.json"))

    outside_dir = tmp_path.anchor + "definitely_outside_allowed_root"
    monkeypatch.setattr(sys, "argv", ["eod_report", "--date", "2026-12-15", "--output-dir", outside_dir, "--skip-alpaca"])
    with pytest.raises(ValueError, match="outside project/temp root"):
        eod_main()

    monkeypatch.setattr(sys, "argv", ["replay_harness", "--output-json", outside_dir + "/out.json"])
    with pytest.raises(ValueError, match="outside project/temp root"):
        replay_main()


def test_eod_cli_cp1252_and_runner_temp(tmp_path):
    j_dir = tmp_path / "runner_j"
    r_dir = tmp_path / "runner_r"
    j_dir.mkdir(parents=True)
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp1252"
    env["PYTHONUTF8"] = "0"
    env["RUNNER_TEMP"] = str(tmp_path)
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
            str(r_dir),
            "--skip-alpaca",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "EOD report written:" in proc.stdout
    assert (r_dir / "eod_audit_2026-12-15.md").is_file()
    assert (r_dir / "eod_audit_2026-12-15.json").is_file()
