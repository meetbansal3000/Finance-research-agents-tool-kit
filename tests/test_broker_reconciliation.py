"""
tests/test_broker_reconciliation.py
Regression tests for Task 2.1:
- Fast-tick live deploy mirrors to Alpaca with Meridian qty & collision-free client_order_id
- PaperTradingEngine.update_position_broker_meta updates open or already-closed positions atomically
- _mirror_open_to_alpaca retains strict 2-tuple return signature
- Canonical eod_report normalizes unrealized_pnl_usd & detects Meridian-vs-Alpaca qty drift
- Daemon idempotent post-close EOD & DriftMonitor trigger runs once per NYSE session >= 16:05 ET
"""

from __future__ import annotations

import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from tools.auto_portfolio_manager import AutoPilotConfig, AutoPortfolioManager
from tools.desk_config import DeskV2Config
from tools.paper_trading import PaperTradingEngine

ET_TZ = ZoneInfo("America/New_York")


def test_fast_tick_live_deploy_mirrors_with_qty_and_persists_broker_meta(tmp_path, monkeypatch):
    import tools.auto_portfolio_manager as apm_mod

    pf = tmp_path / "pf.json"
    pe = PaperTradingEngine(
        portfolio_file=str(pf),
        initial_capital=200_000.0,
        enforce_journal_gate=False,
        real_brokerage_mode=True,
    )
    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "cfg.json"),
        state_path=str(tmp_path / "state.json"),
        log_path=str(tmp_path / "log.jsonl"),
        desk_v2_config=DeskV2Config(enable_macro_regime_gate=False),
        blocked_trades_log_path=str(tmp_path / "blocked.jsonl"),
        shadow_trades_log_path=str(tmp_path / "shadow.jsonl"),
    )
    mgr.update_config(AutoPilotConfig(
        enabled=True,
        allow_after_hours_paper=True,
        auto_deploy_cash=True,
        enable_mc_decision_engine=True,
        mc_fast_tick_invest=True,
        mirror_to_alpaca=True,
        enable_ai_committee_gate=False,
        enable_news_due_diligence=False,
        enable_news_discovery=False,
        enable_dynamic_watchlist=False,
        cash_reserve_usd=20_000.0,
        min_deploy_buffer_usd=5_000.0,
    ))

    # Pretend this temp engine is live portfolio so mirror gate engages
    monkeypatch.setattr(mgr, "_is_live_portfolio_engine", lambda: True)
    monkeypatch.setattr(mgr, "fetch_fast_spots", lambda syms: {"NVDA": 120.0})

    # Seed mc_stats_cache with a strong candidate
    from tools.auto_portfolio_manager import load_auto_pilot_state, save_auto_pilot_state
    st = load_auto_pilot_state(str(tmp_path / "state.json"))
    st["mc_stats_cache"] = {
        "NVDA": {
            "symbol": "NVDA",
            "spot_price": 120.0,
            "mu_daily": 0.008,
            "sigma_daily": 0.015,
            "bias": "LONG",
            "momentum_score": 88,
            "rsi14": 60.0,
            "avg_volume": 5_000_000.0,
            "trend": "BULLISH_BREAKOUT",
            "atr14": 2.4,
        }
    }
    save_auto_pilot_state(st, str(tmp_path / "state.json"))

    submitted = []

    class _FakeBroker:
        is_configured = True
        is_paper = True
        def get_positions(self):
            return []
        def get_orders(self, status="open", limit=50):
            return []
        def get_account(self):
            return {"equity_usd": 200_000.0, "cash_usd": 200_000.0, "buying_power_usd": 200_000.0}
        def submit_order(self, **kw):
            submitted.append(kw)
            return True, "OK", {"id": f"alp_{len(submitted)}", "client_order_id": kw.get("client_order_id") or "cid_1"}

    monkeypatch.setattr(apm_mod, "AlpacaBrokerClient", lambda is_paper=True: _FakeBroker())

    open_et = datetime.datetime(2026, 12, 17, 10, 30, tzinfo=ET_TZ)
    res = mgr.run_fast_tick(execute_trades=True, force_after_hours=True, now_et_override=open_et)
    opens = [a for a in res["actions_taken"] if a.get("ok") and str(a.get("action", "")).startswith("OPEN_")]
    assert len(opens) == 1
    assert opens[0]["alpaca_mirror"]["ok"] is True
    assert len(submitted) >= 1
    assert submitted[0]["quantity"] == int(opens[0]["qty"])
    assert submitted[0].get("run_id")

    pos = pe.load_portfolio()["positions"][0]
    assert pos["alpaca_order_id"] == "alp_1"
    assert pos["broker_sync_status"] == "SYNCED"

    # Legacy 2-tuple signature still holds for _mirror_open_to_alpaca
    tup = mgr._mirror_open_to_alpaca("AAPL", "BUY", 200.0, 190.0, 220.0, mgr.get_config(), broker=_FakeBroker())
    assert isinstance(tup, tuple) and len(tup) == 2


def test_eod_report_reconciles_positions_and_daemon_eod_is_idempotent(tmp_path):
    from scripts.fast_risk_daemon import maybe_run_eod_reconciliation
    from tools.eod_report import generate_eod_report

    j_dir = tmp_path / "journal"
    out_dir = tmp_path / "reports"
    j_dir.mkdir(parents=True, exist_ok=True)
    pf_path = j_dir / "paper_portfolio.json"
    pe = PaperTradingEngine(portfolio_file=str(pf_path), initial_capital=100_000.0, enforce_journal_gate=False)
    eod_dt = datetime.datetime(2026, 12, 17, 16, 10, tzinfo=ET_TZ)
    pe.execute_trade("NVDA", "Equities", "BUY", 10.0, 150.0, current_time=eod_dt.replace(hour=10))

    rep = generate_eod_report(
        report_date="2026-12-17",
        journal_dir=j_dir,
        output_dir=out_dir,
        alpaca_account={"equity_usd": 100_000.0, "last_equity_usd": 100_000.0},
        alpaca_positions=[{"symbol": "NVDA", "qty": "5", "side": "long", "unrealized_pnl_usd": 25.0, "market_value_usd": 775.0}],
        persist=False,
    )
    assert rep["has_recon_break"] is True
    assert rep["position_reconciliation"]["position_recon_ok"] is False
    assert rep["reconciliation"][0]["unrealized_pnl"] == 25.0

    class _MockMgr:
        engine = pe
        def get_config(self):
            return AutoPilotConfig(enabled=True)

    run1 = maybe_run_eod_reconciliation(_MockMgr(), now_et=eod_dt, journal_dir=j_dir, output_dir=out_dir, skip_alpaca_api=True)
    assert run1 is not None and run1["ran"] is True
    assert Path(run1["report"]["json_path"]).is_file()

    # Second call on same date must be skipped idempotently
    run2 = maybe_run_eod_reconciliation(_MockMgr(), now_et=eod_dt + datetime.timedelta(minutes=5), journal_dir=j_dir, output_dir=out_dir, skip_alpaca_api=True)
    assert run2["ran"] is False and run2["reason"] == "ALREADY_GENERATED"


def test_bracket_exit_mirrors_close_to_alpaca_in_fast_tick_and_cycle(tmp_path, monkeypatch):
    from tools.auto_portfolio_manager import AutoPilotConfig, AutoPortfolioManager

    et_tz = ZoneInfo("America/New_York")
    open_dt = datetime.datetime(2026, 11, 24, 11, 0, tzinfo=et_tz)

    for mode in ("fast_tick", "run_cycle"):
        sub_dir = tmp_path / mode
        sub_dir.mkdir(parents=True, exist_ok=True)
        pe = PaperTradingEngine(
            portfolio_file=str(sub_dir / "pf.json"),
            initial_capital=100_000.0,
            enforce_journal_gate=False,
            journal_csv_path=str(sub_dir / "journal.csv"),
            real_brokerage_mode=True,
        )
        ok, _, pos = pe.execute_trade(
            symbol="AAPL",
            asset_class="Equities",
            side="BUY",
            quantity=10.0,
            price=100.0,
            stop_loss_price=95.0,
            current_time=open_dt,
        )
        assert ok is True

        mgr = AutoPortfolioManager(
            engine=pe,
            config_path=str(sub_dir / "cfg.json"),
            state_path=str(sub_dir / "state.json"),
            log_path=str(sub_dir / "log.jsonl"),
            desk_v2_config=DeskV2Config(enable_macro_regime_gate=False),
            blocked_trades_log_path=str(sub_dir / "blocked.jsonl"),
            shadow_trades_log_path=str(sub_dir / "shadow.jsonl"),
        )
        mgr.update_config(AutoPilotConfig(
            enabled=True,
            mirror_to_alpaca=True,
            allow_after_hours_paper=True,
            auto_deploy_cash=False,
            enable_ai_committee_gate=False,
            enable_news_due_diligence=False,
            enable_news_discovery=False,
            enable_dynamic_watchlist=False,
        ))
        monkeypatch.setattr(mgr, "_is_live_portfolio_engine", lambda: True)
        monkeypatch.setattr(mgr, "fetch_fast_spots", lambda syms: {"AAPL": 90.0})
        monkeypatch.setattr(pe, "_batch_fetch_live_quotes", lambda positions, open_orders=None: {"AAPL": 90.0})
        monkeypatch.setattr(mgr, "scan_opportunities", lambda **kwargs: [])
        monkeypatch.setattr(mgr, "analyze_invested_charts", lambda **kwargs: {"evaluations": [], "chart_frames": {}, "chart_signals": {}})

        mirrored_closes = []
        monkeypatch.setattr(
            mgr,
            "_mirror_close_to_alpaca",
            lambda sym, broker=None: (mirrored_closes.append(sym) or True, f"closed {sym}"),
        )

        if mode == "fast_tick":
            res = mgr.run_fast_tick(quotes_override=None, now_et_override=open_dt)
        else:
            res = mgr.run_cycle(quotes_override=None, now_et_override=open_dt)

        assert mirrored_closes == ["AAPL"]
        actions_list = res.get("actions_taken", res.get("actions", []))
        bracket_actions = [a for a in actions_list if a.get("trigger_type") == "BRACKET_EXIT"]
        assert len(bracket_actions) == 1
        assert bracket_actions[0]["alpaca_mirror"]["ok"] is True
