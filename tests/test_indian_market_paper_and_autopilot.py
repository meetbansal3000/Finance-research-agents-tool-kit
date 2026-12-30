"""Tests for Indian Market NSE Calendar, INR Paper Trading, and AutoPortfolioManager."""

from __future__ import annotations

import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from tools.auto_portfolio_manager import (
    AutoPilotConfig,
    AutoPortfolioManager,
    is_indian_market_open,
)
from tools.broker_client import ExecutionCostModel
from tools.fill_model import RealisticFillModel
from tools.indian_market_intel import INDIA_STRATEGY_PRESETS, sync_kite_holdings_to_indian_paper
from tools.market_calendar import is_nse_trading_day, nse_holiday_name
from tools.paper_trading import PaperTradingEngine
from tools.tca_model import TCAModelV2

IST_TZ = ZoneInfo("Asia/Kolkata")


def _make_bullish_ohlcv(start_px: float = 1200.0, n_bars: int = 90) -> pd.DataFrame:
    dates = pd.date_range("2026-09-01", periods=n_bars, freq="B")
    rng = np.linspace(0.0, 0.25, n_bars) + np.sin(np.arange(n_bars) * 0.3) * 0.008
    closes = start_px * (1.0 + rng)
    return pd.DataFrame(
        {
            "Open": closes * 0.996,
            "High": closes * 1.012,
            "Low": closes * 0.992,
            "Close": closes,
            "Volume": np.full(n_bars, 3_500_000.0),
        },
        index=dates,
    )


def test_nse_calendar_and_fill_model_ist_hours():
    # Republic Day Jan 26, 2026 (Monday) is an NSE holiday
    assert is_nse_trading_day(datetime.date(2026, 1, 26)) is False
    assert nse_holiday_name(datetime.date(2026, 1, 26)) == "Republic Day"

    # Regular Tuesday Dec 29, 2026 at 11:00 IST -> OPEN
    ist_open = datetime.datetime(2026, 12, 29, 11, 0, tzinfo=IST_TZ)
    ok_open, _ = RealisticFillModel.check_market_hours("Equities", current_time=ist_open, symbol="RELIANCE.NS")
    assert ok_open is True
    assert is_indian_market_open(ist_open) is True

    # Regular Tuesday Dec 29, 2026 at 16:00 IST -> CLOSED
    ist_closed = datetime.datetime(2026, 12, 29, 16, 0, tzinfo=IST_TZ)
    ok_closed, msg_closed = RealisticFillModel.check_market_hours("Equities", current_time=ist_closed, symbol="RELIANCE.NS")
    assert ok_closed is False
    assert "09:15:00 - 15:30:00 IST" in msg_closed
    assert is_indian_market_open(ist_closed) is False


def test_indian_zerodha_statutory_tca_fees():
    # Delivery BUY ₹100,000 -> STT 0.1% (₹100) + Stamp 0.015% (₹15) + NSE/SEBI/GST (~₹3.6) = ~₹118.62
    fees_del = ExecutionCostModel.calculate_indian_equity_fees(side="BUY", notional_inr=100_000.0, is_intraday=False)
    assert 115.0 <= fees_del <= 125.0

    # Intraday MIS BUY ₹100,000 -> Brokerage ₹20 + Stamp ₹3 + NSE/SEBI/GST (~₹7.2) -> ~₹26-32
    fees_mis = ExecutionCostModel.calculate_indian_equity_fees(side="BUY", notional_inr=100_000.0, is_intraday=True)
    assert 20.0 <= fees_mis <= 35.0

    tca = TCAModelV2.calculate_execution_costs(
        asset_class="Equities",
        side="BUY",
        quantity=100,
        price=1000.0,
        average_daily_volume=2_000_000.0,
        market_region="IN",
        symbol="TCS.NS",
    )
    assert tca["commission_and_clearing_fees_usd"] == fees_del
    assert tca["total_friction_usd"] > fees_del


def test_indian_paper_engine_isolated_inr_and_autopilot_cycle(tmp_path):
    pf_in = tmp_path / "paper_portfolio_in.json"
    cfg_in = tmp_path / "auto_pilot_config_in.json"
    st_in = tmp_path / "auto_pilot_state_in.json"
    log_in = tmp_path / "auto_pilot_log_in.jsonl"

    pe = PaperTradingEngine(
        portfolio_file=str(pf_in),
        market_region="IN",
        real_brokerage_mode=True,
    )
    init_state = pe.load_portfolio()
    assert init_state["currency"] == "INR"
    assert init_state["currency_symbol"] == "₹"
    assert init_state["initial_cash"] == 1_000_000.0

    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(cfg_in),
        state_path=str(st_in),
        log_path=str(log_in),
        market_region="IN",
    )
    cfg = AutoPilotConfig.default_for_region("IN")
    cfg.enabled = True
    cfg.enable_ai_committee_gate = False
    cfg.enable_news_due_diligence = False
    cfg.mc_min_win_prob_pct = 45.0
    mgr.update_config(cfg)

    cands = ["RELIANCE.NS", "TCS.NS", "INFY.NS", "NIFTYBEES.NS"]
    daily_map = {
        "RELIANCE.NS": _make_bullish_ohlcv(1250.0),
        "TCS.NS": _make_bullish_ohlcv(3850.0),
        "INFY.NS": _make_bullish_ohlcv(1820.0),
        "NIFTYBEES.NS": _make_bullish_ohlcv(265.0),
    }
    quotes = {s: round(float(df["Close"].iloc[-1]), 2) for s, df in daily_map.items()}
    now_ist = datetime.datetime(2026, 12, 29, 11, 15, tzinfo=IST_TZ)

    res = mgr.run_cycle(
        execute_trades=True,
        quotes_override=quotes,
        intraday_ohlcv_override=daily_map,
        daily_ohlcv_override=daily_map,
        now_et_override=now_ist,
        long_candidates=cands,
        short_candidates=[],
    )
    assert res["market_region"] == "IN"
    assert res["currency"] == "INR"
    assert res["currency_symbol"] == "₹"
    assert res["market_open"] is True
    opened = [a for a in res["actions_taken"] if a.get("action") == "OPEN_LONG" and a.get("ok")]
    assert len(opened) >= 1
    assert all("alpaca_mirror" not in a for a in opened)

    pf_after = pe.load_portfolio()
    assert len(pf_after["positions"]) >= 1
    assert all(p["symbol"].endswith(".NS") for p in pf_after["positions"])

    # Verify Fast Tick triggers stop-loss cleanly in INR when price plunges -15%
    pos0 = pf_after["positions"][0]
    crash_quotes = dict(quotes)
    crash_quotes[pos0["symbol"]] = round(float(pos0["entry_price"]) * 0.85, 2)
    fast_res = mgr.run_fast_tick(
        execute_trades=True,
        quotes_override=crash_quotes,
        now_et_override=now_ist + datetime.timedelta(minutes=5),
    )
    closed = [a for a in fast_res["actions_taken"] if a.get("action") == "CLOSE" and a.get("ok")]
    assert len(closed) >= 1


def test_indian_presets_and_kite_holdings_sync(tmp_path):
    assert "NIFTY50_SWING" in INDIA_STRATEGY_PRESETS
    assert "NSE_INTRADAY_ORB" in INDIA_STRATEGY_PRESETS

    class _StubKite:
        def is_authenticated(self):
            return True

        def get_holdings(self):
            return True, [{"exchange": "NSE", "tradingsymbol": "INFY", "quantity": 10, "t1_quantity": 0, "last_price": 1800.0}], "OK"

    pe = PaperTradingEngine(portfolio_file=str(tmp_path / "pf_sync.json"), market_region="IN")
    sync_res = sync_kite_holdings_to_indian_paper(engine=pe, kite_client=_StubKite())  # type: ignore[arg-type]
    assert sync_res["ok"] is True
    assert sync_res["imported"] == 1
    assert pe.load_portfolio()["positions"][0]["symbol"] == "INFY.NS"


def test_fast_risk_daemon_indian_region_and_eod(tmp_path, monkeypatch):
    from scripts.fast_risk_daemon import maybe_run_eod_reconciliation, run_daemon_iteration

    pe = PaperTradingEngine(
        portfolio_file=str(tmp_path / "pf_in.json"),
        initial_capital=1_000_000.0,
        market_region="IN",
        enforce_journal_gate=False,
    )
    cfg = AutoPilotConfig.default_for_region("IN")
    cfg.enabled = False
    cfg.allow_after_hours_paper = True
    mgr = AutoPortfolioManager(
        engine=pe,
        market_region="IN",
        config_path=str(tmp_path / "ap_cfg_in.json"),
        state_path=str(tmp_path / "ap_state_in.json"),
        log_path=str(tmp_path / "ap_log_in.jsonl"),
        ai_cache_path=str(tmp_path / "ai_in.json"),
    )
    mgr.update_config(cfg)

    monkeypatch.setattr(
        mgr,
        "fetch_fast_spots",
        lambda symbols, include_candles=False: {s: 1000.0 for s in symbols},
    )
    status_file = tmp_path / "daemon_status_in.json"
    now_ist = datetime.datetime(2026, 12, 29, 15, 40, tzinfo=ZoneInfo("Asia/Kolkata"))
    step = run_daemon_iteration(
        mgr=mgr,
        last_slow_ts=1e9,
        ticks_count=0,
        started_at="2026-12-29T04:00:00Z",
        status_path=str(status_file),
        now_et_override=now_ist,
        skip_slow=True,
    )
    assert step["status"]["market_region"] == "IN"
    assert step["status"]["alpaca_stream_connected"] is False
    assert status_file.is_file()

    eod_res = maybe_run_eod_reconciliation(
        mgr,
        now_et=now_ist,
        journal_dir=tmp_path,
        output_dir=tmp_path / "reports",
    )
    assert eod_res["ran"] is True
    assert (tmp_path / "reports" / "eod_audit_2026-12-29.json").is_file()


def test_options_greek_strategist_nse_option_chain():
    from agents.options_greek_agent import OptionsGreekStrategist
    from tools.ledger import ProvenanceLedger

    strat_agent = OptionsGreekStrategist(ledger=ProvenanceLedger(run_id="test_nse_opt"))
    sample_chain = {
        "spot": 25200.0,
        "expiry": (datetime.date.today() + datetime.timedelta(days=5)).isoformat(),
        "iv": 0.14,
        "strikes": [
            {"strike": 24800, "CE": {"ltp": 495.0, "oi": 120000}, "PE": {"ltp": 32.0, "oi": 950000}},
            {"strike": 25000, "CE": {"ltp": 310.0, "oi": 410000}, "PE": {"ltp": 68.0, "oi": 1400000}},
            {"strike": 25200, "CE": {"ltp": 165.0, "oi": 1250000}, "PE": {"ltp": 152.0, "oi": 1350000}},
            {"strike": 25400, "CE": {"ltp": 72.0, "oi": 1600000}, "PE": {"ltp": 270.0, "oi": 420000}},
            {"strike": 25600, "CE": {"ltp": 26.0, "oi": 1850000}, "PE": {"ltp": 440.0, "oi": 110000}},
        ],
    }
    res = strat_agent.analyze_nse_option_chain(
        underlying="NIFTY",
        strategy_type="iron_condor",
        chain_data=sample_chain,
    )
    assert res["ok"] is True
    assert res["lot_size"] == 75
    assert res["net_premium_per_lot_inr"] > 0.0
    assert res["spot_price"] == 25200.0
    assert res["atm_strike"] == 25200.0
    assert len(res["chain_rows"]) == 5
    seval = res["strategy_evaluation"]
    assert seval["provenance_ledger_id"].startswith("LEDGER_")
    assert "net_delta" in seval["strategy_analysis"]
    assert 0.0 <= seval["probability_simulation"]["probability_metrics"]["probability_of_profit_pct"] <= 100.0

    # Synthetic offline fallback when kite_client is unauthenticated (zero network needed)
    class _UnauthKite:
        def get_option_chain(self, **_kw):
            return {"ok": False, "error": {"type": "MissingSession", "message": "not logged in"}}

    fb = strat_agent.analyze_nse_option_chain(
        underlying="BANKNIFTY",
        strategy_type="short_straddle",
        kite_client=_UnauthKite(),
        chain_data={"spot": 62800.0, "iv": 0.16},
    )
    assert fb["ok"] is True
    assert fb["lot_size"] == 30
    assert len(fb["chain_rows"]) >= 5
    assert fb["strategy_evaluation"]["strategy_name"] == "NSE Short Straddle"


def test_streamlit_indian_kite_cli_tab_smoke():
    import streamlit as st
    from streamlit.testing.v1 import AppTest

    for dg in (getattr(st, "sidebar", None), getattr(st, "_main", None)):
        if dg is not None and hasattr(dg, "_form_data"):
            dg._form_data = None

    dash_path = str(Path(__file__).resolve().parent.parent / "dashboard.py")
    at = AppTest.from_file(dash_path, default_timeout=60)
    at.run()
    at.sidebar.radio[0].set_value("My Portfolio & Positions").run()
    assert not at.exception
    # Switch paper trading desk radio inside My Portfolio & Positions to Indian Market NSE/BSE
    pf_radios = [r for r in at.radio if any("Indian Market" in str(opt) for opt in getattr(r, "options", []))]
    assert pf_radios, "Expected Active Paper Trading Market Desk radio with Indian Market option"
    in_opt = [opt for opt in pf_radios[0].options if "Indian Market" in str(opt)][0]
    pf_radios[0].set_value(in_opt).run()
    assert not at.exception
    assert any("Zerodha Kite CLI" in str(t.label) for t in at.tabs)
