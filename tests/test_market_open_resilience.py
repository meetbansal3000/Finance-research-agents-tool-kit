"""
tests/test_market_open_resilience.py
Regression tests for Task 1.3:
- Algorithmic NYSE holiday & 13:00 ET early-close calendar across years
- Session-aware RTH bar freshness at 09:30-09:35 ET (overnight/Monday/holiday) vs true stale intraday bars
- Alpaca IEX stale fallback to yfinance + now_utc propagation
- Absent-tolerant snapshot timestamps & >2.5% overnight gap quotes without prevDailyBar contamination
- Per-symbol batch_fetch_ohlcv caching (failed downloads not cached as {})
- PENDING_OPEN transient failure retention (without duplicate self-blocking) & max-attempt cap
"""

from __future__ import annotations

import datetime
import json
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from tools.fill_model import RealisticFillModel
from tools.market_data_feed import check_bar_freshness, fetch_us_equity_bars
from tools.paper_trading import PaperTradingEngine

ET_TZ = ZoneInfo("America/New_York")
UTC_TZ = datetime.timezone.utc


def test_algorithmic_nyse_holidays_and_early_closes_across_years():
    from tools.market_calendar import is_nyse_early_close, is_nyse_holiday, nyse_session_close_time

    # Good Friday 2028 (2028-04-14) & Christmas observed / Juneteenth 2029 must work without static tables
    assert is_nyse_holiday(datetime.date(2028, 4, 14)) is True  # Good Friday 2028
    assert is_nyse_holiday(datetime.date(2026, 12, 25)) is True  # Christmas 2026
    assert is_nyse_holiday(datetime.date(2027, 1, 1)) is True    # New Year's 2027
    # Day after Thanksgiving 2028 (Nov 24) & Christmas Eve 2029 (Dec 24) -> 13:00 ET early close
    assert is_nyse_early_close(datetime.date(2028, 11, 24)) is True
    assert nyse_session_close_time(datetime.date(2028, 11, 24)) == datetime.time(13, 0)
    assert is_nyse_early_close(datetime.date(2029, 12, 24)) is True

    # RealisticFillModel & is_eod_entry_cutoff_active obey holiday & 13:00 early close
    good_fri_open = datetime.datetime(2028, 4, 14, 11, 0, tzinfo=ET_TZ)
    ok_hol, msg_hol = RealisticFillModel.check_market_hours("Equities", current_time=good_fri_open)
    assert ok_hol is False and "Holiday" in msg_hol

    early_after = datetime.datetime(2028, 11, 24, 14, 0, tzinfo=ET_TZ)
    ok_ec, _ = RealisticFillModel.check_market_hours("Equities", current_time=early_after)
    assert ok_ec is False


def test_bar_freshness_accepts_monday_open_prior_close_and_falls_back_on_stale_iex(monkeypatch):
    # Monday 2026-12-21 09:31 ET: latest 15m/1h bar from Friday 2026-12-18 15:45 / 15:00 ET must be FRESH
    mon_open_utc = datetime.datetime(2026, 12, 21, 9, 31, tzinfo=ET_TZ).astimezone(UTC_TZ)
    fri_15m = pd.DataFrame(
        {"Open": [100.0], "High": [101.0], "Low": [99.0], "Close": [100.5], "Volume": [1000.0]},
        index=pd.DatetimeIndex([datetime.datetime(2026, 12, 18, 15, 45, tzinfo=ET_TZ).astimezone(UTC_TZ)]),
    )
    res_15m = check_bar_freshness(fri_15m, interval="15m", now_utc=mon_open_utc, max_age_seconds=180)
    assert res_15m["ok"] is True

    # Midday Mon 11:00 ET with Mon 00:00 ET bar must still fail STALE_DATA
    mon_1100_utc = datetime.datetime(2026, 12, 21, 11, 0, tzinfo=ET_TZ).astimezone(UTC_TZ)
    stale_1h = pd.DataFrame(
        {"Open": [100.0], "High": [101.0], "Low": [99.0], "Close": [100.5], "Volume": [1000.0]},
        index=pd.DatetimeIndex([datetime.datetime(2026, 12, 21, 0, 0, tzinfo=ET_TZ).astimezone(UTC_TZ)]),
    )
    res_stale = check_bar_freshness(stale_1h, interval="1h", now_utc=mon_1100_utc, max_age_seconds=180)
    assert res_stale["ok"] is False and res_stale["status"] == "STALE_DATA"

    # Stale non-empty Alpaca IEX bars must trigger yfinance fallback automatically
    monkeypatch.setenv("APCA_API_KEY_ID", "PKTEST")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "SKTEST")
    stale_iex_df = pd.DataFrame(
        {"Open": [100.0], "High": [101.0], "Low": [99.0], "Close": [100.5], "Volume": [1000.0]},
        index=pd.DatetimeIndex([mon_1100_utc - datetime.timedelta(hours=3)]),
    )
    fresh_yf_df = pd.DataFrame(
        {"Open": [102.0], "High": [103.0], "Low": [101.0], "Close": [102.5], "Volume": [2000.0]},
        index=pd.DatetimeIndex([mon_1100_utc - datetime.timedelta(minutes=1)]),
    )
    monkeypatch.setattr("tools.market_data_feed.fetch_alpaca_iex_bars", lambda *a, **kw: stale_iex_df)
    monkeypatch.setattr("tools.market_data_feed.fetch_yfinance_bars", lambda *a, **kw: fresh_yf_df)

    feed_out = fetch_us_equity_bars("NVDA", interval="1m", check_freshness=True, max_age_seconds=180, now_utc=mon_1100_utc)
    assert feed_out["ok"] is True
    assert feed_out["source"] == "yfinance"


def test_alpaca_snapshot_gap_open_uses_fresh_quote_and_rejects_stale_prev_close(monkeypatch):
    from tools.broker_client import AlpacaBrokerClient

    # Thursday 2026-12-17 09:31 ET (14:31 UTC)
    monkeypatch.setattr("tools.market_data_feed.is_us_regular_market_hours", lambda now_utc=None: True)

    # Gap +8% overnight ($100 -> $108), tight quote ($107.95-$108.05), stale yesterday trade, no dailyBar yet
    # + Stale-only ticker with wide broken quote and no dailyBar must be omitted rather than returning yesterday's $100
    payload = {
        "NVDA": {
            "latestTrade": {"p": 100.0, "t": "2026-12-16T20:59:59Z"},
            "latestQuote": {"bp": 107.95, "ap": 108.05, "t": "2026-12-17T14:30:50Z"},
            "dailyBar": None,
            "prevDailyBar": {"c": 100.0},
        },
        "DEAD": {
            "latestTrade": {"p": 100.0, "t": "2026-12-16T20:59:59Z"},
            "latestQuote": {"bp": 90.0, "ap": 120.0, "t": "2026-12-17T14:30:50Z"},
            "dailyBar": None,
            "prevDailyBar": {"c": 100.0},
        },
    }

    class _Resp:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return json.dumps(payload).encode("utf-8")

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: _Resp())
    client = AlpacaBrokerClient(api_key="PKTEST", secret_key="SKTEST", is_paper=True)
    open_utc = datetime.datetime(2026, 12, 17, 14, 31, 0, tzinfo=UTC_TZ)
    snaps = client.get_latest_snapshots(["NVDA", "DEAD"], now_utc=open_utc)
    assert snaps["NVDA"] == pytest.approx(108.0, abs=0.01)
    assert "DEAD" not in snaps


def test_working_order_retains_on_transient_fail_and_caps_attempts(tmp_path, monkeypatch):
    pe = PaperTradingEngine(
        portfolio_file=str(tmp_path / "wo_pf.json"),
        initial_capital=200_000.0,
        enforce_journal_gate=False,
        real_brokerage_mode=True,
    )
    closed_et = datetime.datetime(2026, 12, 16, 20, 0, tzinfo=ET_TZ)
    ok_q, _, ord_rec = pe.execute_trade(
        "MSFT", "Equities", "BUY", 10.0, 400.0,
        current_time=closed_et, enforce_market_hours=False, queue_if_closed=True,
    )
    assert ok_q is True and ord_rec["status"] == "PENDING_OPEN"

    # Transient failure twice -> restored in open_orders with fill_attempts incremented (no duplicate self-block)
    orig_exec = pe.execute_trade
    fail_flag = {"fail": True}
    def _flaky_exec(*args, **kwargs):
        if fail_flag["fail"] and kwargs.get("order_type") == "market":
            return False, "Transient broker quote unavailable", {"status": "TRANSIENT_ERROR"}
        return orig_exec(*args, **kwargs)

    monkeypatch.setattr(pe, "execute_trade", _flaky_exec)
    open_et = datetime.datetime(2026, 12, 17, 10, 0, tzinfo=ET_TZ)
    st1 = pe.mark_to_market(quotes={"MSFT": 402.0}, current_time=open_et)
    assert len(st1["open_orders"]) == 1
    assert st1["open_orders"][0]["fill_attempts"] == 1

    # Recovers on next tick -> fills cleanly into position!
    fail_flag["fail"] = False
    st2 = pe.mark_to_market(quotes={"MSFT": 402.0}, current_time=open_et + datetime.timedelta(seconds=5))
    assert len(st2["open_orders"]) == 0
    assert len(st2["positions"]) == 1 and st2["positions"][0]["symbol"] == "MSFT"


def test_working_order_permanent_cap_stops_after_3_attempts(tmp_path, monkeypatch):
    pe = PaperTradingEngine(
        portfolio_file=str(tmp_path / "wo_cap_pf.json"),
        initial_capital=200_000.0,
        enforce_journal_gate=False,
        real_brokerage_mode=True,
    )
    closed_et = datetime.datetime(2026, 12, 16, 20, 0, tzinfo=ET_TZ)
    ok_q, _, _ = pe.execute_trade(
        "AAPL", "Equities", "BUY", 10.0, 200.0,
        current_time=closed_et, enforce_market_hours=False, queue_if_closed=True,
    )
    assert ok_q is True
    monkeypatch.setattr(pe, "execute_trade", lambda *a, **kw: (False, "Transient unavailable", {"status": "TRANSIENT"}))
    open_et = datetime.datetime(2026, 12, 17, 10, 0, tzinfo=ET_TZ)
    for i in range(3):
        st = pe.mark_to_market(quotes={"AAPL": 201.0}, current_time=open_et + datetime.timedelta(seconds=i))
    assert len(st["open_orders"]) == 0
    assert any(ev.get("event") == "WORKING_ORDER_REJECTED" and ev.get("fill_attempts") == 3 for ev in st["brokerage_events"])


def test_batch_fetch_ohlcv_caches_per_symbol_and_skips_failed_empty(monkeypatch):
    import tools.auto_portfolio_manager as apm_mod

    apm_mod.clear_chart_cache()
    calls = {"n": 0}
    idx = pd.date_range("2026-12-01", periods=5, freq="B", tz="UTC")
    good_df = pd.DataFrame(
        {"Open": [10.0]*5, "High": [11.0]*5, "Low": [9.0]*5, "Close": [10.5]*5, "Volume": [1000.0]*5},
        index=idx,
    )

    def _fake_dl(tickers, **_kw):
        calls["n"] += 1
        # Fail on first call completely; return NVDA only on second call
        if calls["n"] == 1:
            raise RuntimeError("transient yf error")
        return pd.concat({"NVDA": good_df}, axis=1) if isinstance(tickers, list) and len(tickers) > 1 else good_df

    monkeypatch.setattr(apm_mod.yf, "download", _fake_dl)
    res1 = apm_mod.batch_fetch_ohlcv(["NVDA", "BAD"], period="5d", interval="1d", ttl_seconds=60.0)
    assert res1 == {}
    # Next call must NOT read empty cache; must retry and cache valid NVDA while skipping missing BAD
    res2 = apm_mod.batch_fetch_ohlcv(["NVDA", "BAD"], period="5d", interval="1d", ttl_seconds=60.0)
    assert "NVDA" in res2 and "BAD" not in res2
    assert calls["n"] == 2

