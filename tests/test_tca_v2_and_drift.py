"""
tests/test_tca_v2_and_drift.py
Offline unit tests for Milestone 2:
- TCA v2 tiered spreads, 1-min participation slippage, short borrow & SSR flags
- PaperTradingEngine UUID4 trade_uuid, gross vs net P&L, concurrent dedup, atomic save, quote sanity
- Non-overlapping slow-scan guard in scripts/fast_risk_daemon.py
- Alpaca vs Meridian DriftMonitor pairing, slippage bps, latency, P&L divergence, and persistence
"""

from __future__ import annotations

import datetime
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

import pytest

from scripts.fast_risk_daemon import run_daemon_iteration
from tools.alpaca_stream import AlpacaMarketStream
from tools.auto_portfolio_manager import AutoPilotConfig, AutoPortfolioManager
from tools.broker_client import AlpacaBrokerClient
from tools.desk_config import DeskV2Config
from tools.desk_data_loader import load_drift_summaries
from tools.drift_monitor import DriftMonitor
from tools.paper_trading import PaperTradingEngine
from tools.tca_model import TCAModelV2

ET_TZ = ZoneInfo("America/New_York")
OPEN_TUE_ET = datetime.datetime(2026, 11, 24, 11, 0, tzinfo=ET_TZ)


def test_tca_v2_tiered_spread_participation_and_ssr():
    cfg = DeskV2Config(max_vol_participation_pct=0.02)

    liquid = TCAModelV2.calculate_execution_costs(
        asset_class="Equities",
        side="BUY",
        quantity=100.0,
        price=150.0,
        average_daily_volume=5_000_000.0,
        recent_1m_volume=25_000.0,
        config=cfg,
    )
    sub10 = TCAModelV2.calculate_execution_costs(
        asset_class="Equities",
        side="BUY",
        quantity=1500.0,
        price=6.0,
        average_daily_volume=80_000.0,
        recent_1m_volume=2_000.0,
        config=cfg,
    )

    assert liquid["liquidity_tier"] == "LARGE_CAP_LIQUID"
    assert sub10["liquidity_tier"] == "SUB10_ILLIQUID"
    assert sub10["friction_basis_points"] > liquid["friction_basis_points"] * 5.0
    assert sub10["participation_breach"] is True
    assert liquid["participation_breach"] is False

    # Live bid/ask overrides tiered fallback
    quoted = TCAModelV2.calculate_execution_costs(
        asset_class="Equities",
        side="BUY",
        quantity=100.0,
        price=100.0,
        live_bid=99.95,
        live_ask=100.05,
        config=cfg,
    )
    assert quoted["spread_source"] == "live_quote"
    assert quoted["full_spread_bps"] == pytest.approx(10.0, abs=0.2)

    # Shorting a sharp down-mover flags SSR / uptick risk and HTB borrow rate
    ssr_short = TCAModelV2.calculate_execution_costs(
        asset_class="Equities",
        side="SELL",
        quantity=500.0,
        price=8.0,
        average_daily_volume=100_000.0,
        intraday_change_pct=-0.14,
        config=cfg,
    )
    assert ssr_short["ssr_triggered"] is True
    assert "SSR_UPTICK_RULE_RISK" in ssr_short["ssr_warning"]
    assert ssr_short["short_borrow_annual_rate"] == pytest.approx(cfg.short_borrow_annual_rate_htb)
    assert ssr_short["estimated_daily_borrow_cost_usd"] > 0.0


def test_paper_trading_uuid_net_tca_pnl_and_legacy_toggle(tmp_path):
    engine = PaperTradingEngine(
        portfolio_file=str(tmp_path / "pf_v2.json"),
        initial_capital=100_000.0,
        enforce_journal_gate=False,
        real_brokerage_mode=True,
        use_tca_v2=True,
    )
    ok, _, pos = engine.execute_trade(
        symbol="NVDA",
        asset_class="Equities",
        side="BUY",
        quantity=100.0,
        price=100.0,
        average_daily_volume=200_000.0,
        current_time=OPEN_TUE_ET,
    )
    assert ok is True
    assert pos["position_id"].startswith("POS_")
    assert pos["order_id"].startswith("ORD_")
    parsed_uuid = uuid.UUID(pos["trade_uuid"])
    assert parsed_uuid.version == 4
    assert pos["tca"]["model_version"] == "tca_v2"

    c_ok, _, ct = engine.close_position(pos["position_id"], exit_price=110.0, reason="Take Profit")
    assert c_ok is True
    assert ct["trade_uuid"] == pos["trade_uuid"]
    assert ct["gross_realized_pnl"] == pytest.approx(1000.0, abs=0.01)
    expected_net = round(
        ct["gross_realized_pnl"]
        - ct["entry_tca_friction_usd"]
        - ct["exit_tca_friction_usd"]
        - ct["borrow_cost"],
        2,
    )
    assert ct["net_realized_pnl"] == pytest.approx(expected_net, abs=0.02)
    assert ct["realized_pnl"] == pytest.approx(ct["net_realized_pnl"], abs=0.01)
    assert ct["spread_cost"] > 0.0
    assert ct["slippage_cost"] > 0.0

    # Toggle use_tca_v2=False -> falls back cleanly to legacy ExecutionCostModel
    legacy_engine = PaperTradingEngine(
        portfolio_file=str(tmp_path / "pf_legacy.json"),
        initial_capital=100_000.0,
        enforce_journal_gate=False,
        real_brokerage_mode=True,
        use_tca_v2=False,
    )
    ok_l, _, pos_l = legacy_engine.execute_trade(
        symbol="AAPL",
        asset_class="Equities",
        side="BUY",
        quantity=100.0,
        price=100.0,
        current_time=OPEN_TUE_ET,
    )
    assert ok_l is True
    assert "model_version" not in pos_l["tca"]


def test_concurrent_duplicate_symbol_guard_and_atomic_save(tmp_path):
    pf_path = tmp_path / "concurrent_pf.json"
    engine = PaperTradingEngine(
        portfolio_file=str(pf_path),
        initial_capital=100_000.0,
        enforce_journal_gate=False,
        real_brokerage_mode=True,
    )

    def _submit(_idx: int):
        return engine.execute_trade(
            symbol="AMD",
            asset_class="Equities",
            side="BUY",
            quantity=10.0,
            price=120.0,
            current_time=OPEN_TUE_ET,
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_submit, range(6)))

    successes = [r for r in results if r[0] is True]
    rejections = [r for r in results if r[0] is False]
    assert len(successes) == 1
    assert len(rejections) == 5
    assert all(r[2].get("status") == "REJECTED_DUPLICATE_SYMBOL" for r in rejections)

    state = engine.load_portfolio()
    assert len(state["positions"]) == 1
    tmp_leftovers = list(tmp_path.glob("*.tmp.*"))
    assert tmp_leftovers == []


def test_quote_staleness_and_abnormal_tick_sanity_guard(tmp_path):
    engine = PaperTradingEngine(
        portfolio_file=str(tmp_path / "sanity_pf.json"),
        initial_capital=100_000.0,
        enforce_journal_gate=False,
        real_brokerage_mode=True,
    )

    # 1. Missing timestamp during market hours rejected when enforce_quote_staleness=True
    ok_missing_ts, _, res_missing_ts = engine.execute_trade(
        symbol="MSFT",
        asset_class="Equities",
        side="BUY",
        quantity=10.0,
        price=400.0,
        current_time=OPEN_TUE_ET,
        enforce_quote_staleness=True,
    )
    assert ok_missing_ts is False
    assert res_missing_ts["status"] == "REJECTED_STALE_QUOTE"

    # 2. Abnormal entry price relative to reference_price rejected
    ok_spike_entry, _, res_spike_entry = engine.execute_trade(
        symbol="MSFT",
        asset_class="Equities",
        side="BUY",
        quantity=10.0,
        price=500.0,
        reference_price=400.0,
        quote_timestamp=OPEN_TUE_ET,
        current_time=OPEN_TUE_ET,
        enforce_quote_staleness=True,
    )
    assert ok_spike_entry is False
    assert res_spike_entry["status"] == "REJECTED_ABNORMAL_TICK"

    # 3. Open valid position with stop-loss at $90.00
    ok_open, _, _ = engine.execute_trade(
        symbol="NVDA",
        asset_class="Equities",
        side="BUY",
        quantity=50.0,
        price=100.0,
        stop_loss_price=90.0,
        quote_timestamp=OPEN_TUE_ET,
        current_time=OPEN_TUE_ET,
        enforce_quote_staleness=True,
    )
    assert ok_open is True

    # Stale MTM quote must NOT trigger stop-loss
    stale_ts = OPEN_TUE_ET - datetime.timedelta(minutes=10)
    st_stale = engine.mark_to_market(
        quotes={"NVDA": 70.0},
        quote_timestamps={"NVDA": stale_ts},
        current_time=OPEN_TUE_ET + datetime.timedelta(seconds=10),
        enforce_tick_sanity=True,
    )
    assert len(st_stale["positions"]) == 1
    assert any(ev.get("event") == "STALE_QUOTE_IGNORED" for ev in st_stale["brokerage_events"])

    # Single unconfirmed sub-minute -25% tick ($75) must be held without triggering stop
    t_spike1 = OPEN_TUE_ET + datetime.timedelta(seconds=15)
    st_spike1 = engine.mark_to_market(
        quotes={"NVDA": 75.0},
        current_time=t_spike1,
        enforce_tick_sanity=True,
    )
    assert len(st_spike1["positions"]) == 1
    assert st_spike1["positions"][0]["current_price"] == pytest.approx(100.0, abs=0.01)
    assert any(ev.get("event") == "ABNORMAL_TICK_HELD" for ev in st_spike1["brokerage_events"])

    # Second confirming tick within 2% ($75.20) confirms the move and triggers stop-loss
    st_spike2 = engine.mark_to_market(
        quotes={"NVDA": 75.20},
        current_time=t_spike1 + datetime.timedelta(seconds=5),
        enforce_tick_sanity=True,
    )
    assert len(st_spike2["positions"]) == 0
    assert len(st_spike2["closed_trades"]) == 1
    assert "STOP_LOSS_TRIGGERED" in st_spike2["closed_trades"][0]["close_reason"]


def test_daemon_non_overlapping_slow_scan_guard(tmp_path, monkeypatch):
    pe = PaperTradingEngine(portfolio_file=str(tmp_path / "d_pf.json"), enforce_journal_gate=False)
    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "cfg.json"),
        state_path=str(tmp_path / "state.json"),
        log_path=str(tmp_path / "log.jsonl"),
    )
    mgr.update_config(AutoPilotConfig(enabled=False, slow_scan_seconds=60))

    slow_calls = {"n": 0}
    monkeypatch.setattr(mgr, "run_slow_scan", lambda **_kw: slow_calls.__setitem__("n", slow_calls["n"] + 1) or {})

    busy_lock = threading.Lock()
    assert busy_lock.acquire(blocking=False) is True
    try:
        step = run_daemon_iteration(
            mgr=mgr,
            last_slow_ts=0.0,
            ticks_count=0,
            started_at="2026-12-15T15:00:00Z",
            status_path=str(tmp_path / "daemon_status.json"),
            force_slow=True,
            slow_scan_lock=busy_lock,
        )
    finally:
        busy_lock.release()

    assert step["status"]["mode"] == "SKIPPED_OVERLAP"
    assert step["result"]["status"] == "SKIPPED_OVERLAP"
    assert step["result"]["overlap_skipped"] is True
    assert slow_calls["n"] == 0


def test_drift_monitor_pairing_slippage_and_persistence(tmp_path):
    j_dir = tmp_path / "journal"
    drift_dir = j_dir / "drift_summaries"
    monitor = DriftMonitor(drift_dir=drift_dir, timestamp_window_seconds=120.0)

    uid_nvda = str(uuid.uuid4())
    meridian_fills = [
        {
            "trade_uuid": uid_nvda,
            "symbol": "NVDA",
            "side": "BUY",
            "quantity": 100.0,
            "effective_entry_price": 150.00,
            "opened_at": "2026-12-15T14:30:00+00:00",
        },
        {
            "symbol": "AAPL",
            "side": "SELL",
            "quantity": 50.0,
            "fill_price": 200.00,
            "executed_at": "2026-12-15T14:35:00+00:00",
        },
    ]
    alpaca_fills = [
        {
            "trade_uuid": uid_nvda,
            "symbol": "NVDA",
            "side": "BUY",
            "filled_qty": 100.0,
            "filled_avg_price": 150.15,  # +10 bps worse for BUY
            "filled_at": "2026-12-15T14:30:02+00:00",  # +2s latency
        },
        {
            "symbol": "AAPL",
            "side": "SELL",
            "filled_qty": 50.0,
            "filled_avg_price": 199.80,  # +10 bps worse for SELL
            "filled_at": "2026-12-15T14:35:05+00:00",  # +5s latency
        },
    ]

    summary = monitor.analyze_session_drift(
        meridian_fills=meridian_fills,
        alpaca_fills=alpaca_fills,
        session_date="2026-12-15",
        persist=True,
    )
    assert summary["paired_count"] == 2
    assert summary["unpaired_meridian_count"] == 0
    assert summary["unpaired_alpaca_count"] == 0
    assert summary["mean_slippage_bps"] == pytest.approx(10.0, abs=0.05)
    assert summary["mean_latency_seconds"] == pytest.approx(3.5, abs=0.01)
    # NVDA: (150.00 - 150.15) * 100 = -15.0; AAPL: (199.80 - 200.00) * 50 = -10.0 -> total = -25.0
    assert summary["total_pnl_divergence_usd"] == pytest.approx(-25.0, abs=0.01)
    assert summary["by_ticker"]["NVDA"]["mean_slippage_bps"] == pytest.approx(10.0, abs=0.05)

    saved_path = monitor.save_daily_summary(summary, session_date="2026-12-15")
    assert saved_path.is_file()
    loaded = load_drift_summaries(journal_dir=j_dir)
    assert len(loaded) == 1
    row = loaded[0]
    for key in (
        "session_date",
        "paired_count",
        "unpaired_meridian_count",
        "unpaired_alpaca_count",
        "mean_slippage_bps",
        "mean_latency_seconds",
        "total_pnl_divergence_usd",
        "by_ticker",
    ):
        assert row[key] == summary[key]


def test_iex_wide_spread_and_trade_deviation_filter_and_brk_normalization(monkeypatch):
    ticks = []
    stream = AlpacaMarketStream(
        api_key="PK_TEST",
        secret_key="SK_TEST",
        on_tick=lambda sym, px: ticks.append((sym, px)),
    )

    # 1. Seed a real trade tick for VIRT at $50.00, then send phantom wide-spread quote bp=49.71 / ap=59.00 (17.1% spread)
    cnt1 = stream.process_stream_payload(
        json.dumps([
            {"T": "t", "S": "VIRT", "p": 50.00},
            {"T": "q", "S": "VIRT", "bp": 49.71, "ap": 59.00},
        ])
    )
    assert cnt1 == 1
    assert stream.get_fresh_prices(["VIRT"], max_age_seconds=10.0)["VIRT"] == pytest.approx(50.00, abs=0.01)
    assert stream.get_status()["filtered_quotes"] == 1

    # 2. Narrow spread quote (<2.5% width) that still deviates >2.5% from last trade ($50 -> $52.50 = +5%) is also rejected
    cnt2 = stream.process_stream_payload(
        json.dumps([{"T": "q", "S": "VIRT", "bp": 52.45, "ap": 52.55}])
    )
    assert cnt2 == 0
    assert stream.get_fresh_prices(["VIRT"], max_age_seconds=10.0)["VIRT"] == pytest.approx(50.00, abs=0.01)
    assert stream.get_status()["filtered_quotes"] == 2

    # 3. AlpacaBrokerClient.get_latest_snapshots: BRK-B -> BRK.B normalization + wide-spread latestQuote fallback to dailyBar
    captured = {}

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({
                "BRK.B": {
                    "latestTrade": None,
                    "latestQuote": {"bp": 450.0, "ap": 450.5},
                    "dailyBar": {"c": 450.2},
                },
                "VIRT": {
                    "latestTrade": None,
                    "latestQuote": {"bp": 49.71, "ap": 59.00},
                    "dailyBar": {"c": 50.10},
                },
            }).encode("utf-8")

    def _fake_urlopen(req, timeout=8):
        captured["url"] = req.full_url
        return _FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    client = AlpacaBrokerClient(api_key="PKTEST123456", secret_key="SKTEST123456", is_paper=True)
    snaps = client.get_latest_snapshots(["BRK-B", "VIRT"])
    assert "symbols=BRK.B,VIRT" in captured["url"]
    assert snaps["BRK-B"] == pytest.approx(450.25, abs=0.01)
    assert snaps["BRK.B"] == pytest.approx(450.25, abs=0.01)
    # VIRT wide-spread quote (17.1%) rejected -> falls back cleanly to dailyBar close 50.10
    assert snaps["VIRT"] == pytest.approx(50.10, abs=0.01)


def test_execute_trade_preserves_simulated_current_time_on_last_quote_at(tmp_path, monkeypatch):
    """Simulated open-market trades preserve last_quote_at and never leak yfinance lookups for omitted positions."""
    pe = PaperTradingEngine(
        portfolio_file=str(tmp_path / "pf_sim_time.json"),
        initial_capital=100_000.0,
        enforce_journal_gate=False,
    )
    sim_t0 = datetime.datetime(2026, 12, 17, 10, 15, 0, tzinfo=ET_TZ)
    ok, msg, pos = pe.execute_trade(
        "MSFT",
        "Equities",
        "BUY",
        10.0,
        400.0,
        quote_timestamp=sim_t0,
        current_time=sim_t0,
        enforce_quote_staleness=True,
    )
    assert ok is True, msg
    loaded = pe.load_portfolio()["positions"][0]
    assert loaded["last_quote_at"].startswith("2026-12-17T15:15:00")
    assert pos["last_quote_at"].startswith("2026-12-17T15:15:00")

    def _boom(*_a, **_kw):
        raise AssertionError("Unexpected yfinance lookup when explicit quotes were supplied")

    monkeypatch.setattr("tools.paper_trading.yf.Ticker", _boom)
    ok2, msg2, _ = pe.execute_trade(
        "AAPL",
        "Equities",
        "BUY",
        5.0,
        200.0,
        quote_timestamp=sim_t0,
        current_time=sim_t0,
        enforce_quote_staleness=True,
    )
    assert ok2 is True, msg2

