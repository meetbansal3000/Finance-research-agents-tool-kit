"""Unit tests for Hybrid 24/7 Indian Market Data Service and KiteMarketProvider."""

from __future__ import annotations

import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from terminal.providers.base import MarketDataProvider, OHLCVBar, TickEvent
from terminal.providers.kite_feed import KiteMarketProvider
from tools.india_market import (
    INDIA_DEFAULT_WATCHLIST,
    INDIA_EXCHANGES,
    INDIA_INDICES_MAP,
    IST_TZ,
    HybridIndiaMarketService,
    is_india_market_open,
    is_india_symbol,
    to_kite_symbol,
    to_yfinance_symbol,
)


def _sample_yf_df() -> pd.DataFrame:
    idx = pd.to_datetime(
        [
            "2026-12-24 09:15:00+05:30",
            "2026-12-28 09:15:00+05:30",
        ]
    )
    return pd.DataFrame(
        {
            "Open": [3950.0, 4000.0],
            "High": [4010.0, 4120.0],
            "Low": [3940.0, 3990.0],
            "Close": [4000.0, 4100.0],
            "Volume": [1200000.0, 1850000.0],
        },
        index=idx,
    )


def _make_kite_mock(*, installed: bool = True, session_active: bool = True) -> MagicMock:
    client = MagicMock()
    client.is_installed.return_value = installed
    client.version.return_value = "0.2.5"
    if not installed:
        client.doctor.return_value = {"ok": False}
    elif session_active:
        client.doctor.return_value = {
            "ok": True,
            "version": "0.2.5",
            "auth": {"access_token": {"present": True, "value": "***"}},
            "api": {"checked": True, "ok": True},
        }
    else:
        client.doctor.return_value = {
            "ok": False,
            "version": "0.2.5",
            "auth": {"access_token": {"present": False, "value": None}},
            "api": {"checked": False, "reason": "not logged in"},
            "setup": ["run `kite auth login`"],
        }
    return client


# ---------------------------------------------------------------------------
# Constants & Symbol Normalization
# ---------------------------------------------------------------------------


def test_constants_and_indices_map():
    assert INDIA_EXCHANGES == ("NSE", "BSE", "NFO", "BFO", "MCX", "CDS", "BCD", "NCO")
    assert "NSE:RELIANCE" in INDIA_DEFAULT_WATCHLIST
    assert "NSE:NIFTY 50" in INDIA_DEFAULT_WATCHLIST
    assert "NSE:NIFTY BANK" in INDIA_DEFAULT_WATCHLIST
    assert INDIA_INDICES_MAP["NSE:NIFTY 50"] == "^NSEI"
    assert INDIA_INDICES_MAP["^NSEI"] == "NSE:NIFTY 50"
    assert INDIA_INDICES_MAP["NSE:NIFTY BANK"] == "^NSEBANK"
    assert INDIA_INDICES_MAP["^NSEBANK"] == "NSE:NIFTY BANK"
    assert INDIA_INDICES_MAP["BSE:SENSEX"] == "^BSESN"
    assert INDIA_INDICES_MAP["^BSESN"] == "BSE:SENSEX"
    assert INDIA_INDICES_MAP["NSE:INDIA VIX"] == "^INDIAVIX"
    assert INDIA_INDICES_MAP["^INDIAVIX"] == "NSE:INDIA VIX"


@pytest.mark.parametrize(
    ("sym", "expected"),
    [
        ("NSE:TCS", True),
        ("BSE:RELIANCE", True),
        ("NFO:NIFTY26DEC25000CE", True),
        ("MCX:GOLD26FEBFUT", True),
        ("TCS.NS", True),
        ("RELIANCE.BO", True),
        ("^NSEI", True),
        ("^BSESN", True),
        ("NIFTY 50", True),
        ("AAPL", False),
        ("MSFT", False),
        ("BTC/USD", False),
        ("", False),
    ],
)
def test_is_india_symbol(sym: str, expected: bool):
    assert is_india_symbol(sym) is expected


def test_symbol_normalization_both_directions():
    assert to_kite_symbol("TCS.NS") == "NSE:TCS"
    assert to_kite_symbol("reliance.bo") == "BSE:RELIANCE"
    assert to_kite_symbol("^NSEI") == "NSE:NIFTY 50"
    assert to_kite_symbol("^NSEBANK") == "NSE:NIFTY BANK"
    assert to_kite_symbol("^BSESN") == "BSE:SENSEX"
    assert to_kite_symbol("^INDIAVIX") == "NSE:INDIA VIX"
    assert to_kite_symbol("NSE:INFY") == "NSE:INFY"
    assert to_kite_symbol("INFY") == "NSE:INFY"

    assert to_yfinance_symbol("NSE:TCS") == "TCS.NS"
    assert to_yfinance_symbol("BSE:SBIN") == "SBIN.BO"
    assert to_yfinance_symbol("NSE:NIFTY 50") == "^NSEI"
    assert to_yfinance_symbol("NSE:NIFTY BANK") == "^NSEBANK"
    assert to_yfinance_symbol("BSE:SENSEX") == "^BSESN"
    assert to_yfinance_symbol("NSE:INDIA VIX") == "^INDIAVIX"
    assert to_yfinance_symbol("TCS.NS") == "TCS.NS"


# ---------------------------------------------------------------------------
# IST Market Hours
# ---------------------------------------------------------------------------


def test_is_india_market_open_sessions():
    # Tuesday 2026-12-29 09:05 IST -> PRE_OPEN
    pre_open = datetime.datetime(2026, 12, 29, 9, 5, tzinfo=IST_TZ)
    res_pre = is_india_market_open(pre_open)
    assert res_pre["session"] == "PRE_OPEN"
    assert res_pre["is_open"] is False
    assert "09:05:00 IST" in res_pre["ist_time"]

    # Tuesday 2026-12-29 09:15 IST -> REGULAR open boundary
    reg_open = datetime.datetime(2026, 12, 29, 9, 15, tzinfo=IST_TZ)
    res_reg = is_india_market_open(reg_open)
    assert res_reg["session"] == "REGULAR"
    assert res_reg["is_open"] is True

    # Tuesday 2026-12-29 15:30 IST -> CLOSED boundary
    reg_close = datetime.datetime(2026, 12, 29, 15, 30, tzinfo=IST_TZ)
    res_after = is_india_market_open(reg_close)
    assert res_after["session"] == "CLOSED"
    assert res_after["is_open"] is False

    # After-hours 21:00 IST
    night = datetime.datetime(2026, 12, 29, 21, 0, tzinfo=IST_TZ)
    assert is_india_market_open(night)["session"] == "CLOSED"
    assert is_india_market_open(night)["is_open"] is False

    # Saturday 11:00 IST -> CLOSED
    weekend = datetime.datetime(2026, 12, 26, 11, 0, tzinfo=IST_TZ)
    assert is_india_market_open(weekend)["session"] == "CLOSED"
    assert is_india_market_open(weekend)["is_open"] is False

    # UTC datetime conversion: 04:30 UTC == 10:00 IST (Tuesday -> REGULAR)
    utc_dt = datetime.datetime(2026, 12, 29, 4, 30, tzinfo=datetime.timezone.utc)
    res_utc = is_india_market_open(utc_dt)
    assert res_utc["session"] == "REGULAR"
    assert res_utc["is_open"] is True
    assert "10:00:00 IST" in res_utc["ist_time"]


# ---------------------------------------------------------------------------
# HybridIndiaMarketService: Mocked Kite Live Path
# ---------------------------------------------------------------------------


def test_hybrid_service_kite_live_status_and_quotes():
    kite = _make_kite_mock(installed=True, session_active=True)
    kite.get_quote.return_value = {
        "NSE:INFY": {
            "instrument_token": 408065,
            "timestamp": "2026-12-29 14:10:00",
            "last_price": 1520.5,
            "volume": 5400100,
            "ohlc": {"open": 1500.0, "high": 1530.0, "low": 1495.0, "close": 1500.0},
            "depth": {
                "buy": [{"price": 1520.4, "quantity": 100, "orders": 2}],
                "sell": [{"price": 1520.6, "quantity": 50, "orders": 1}],
            },
        },
        "NSE:TCS": {
            "instrument_token": 2953217,
            "timestamp": "2026-12-29 14:10:00",
            "last_price": 4120.0,
            "volume": 1900000,
            "ohlc": {"open": 4100.0, "high": 4140.0, "low": 4080.0, "close": 4000.0},
            "depth": {"buy": [], "sell": []},
        },
    }

    svc = HybridIndiaMarketService(kite_client=kite)
    st = svc.status()
    assert st["installed"] is True
    assert st["session_active"] is True
    assert st["mode"] == "Kite Live"
    assert st["login_hint"] is None

    q = svc.get_quote("INFY.NS")
    assert q["symbol"] == "INFY.NS"
    assert q["kite_symbol"] == "NSE:INFY"
    assert q["yf_symbol"] == "INFY.NS"
    assert q["last_price"] == 1520.5
    assert q["prev_close"] == 1500.0
    assert q["change"] == 20.5
    assert q["change_pct"] == pytest.approx(1.3667, abs=1e-3)
    assert q["currency"] == "INR"
    assert q["source"] == "kite"
    assert len(q["depth"]["buy"]) == 1

    # Single batched Kite quote call
    kite.get_quote.reset_mock()
    batch = svc.get_batch_quotes(["NSE:INFY", "TCS.NS"])
    assert kite.get_quote.call_count == 1
    assert set(batch.keys()) == {"NSE:INFY", "TCS.NS"}
    assert batch["NSE:INFY"]["source"] == "kite"
    assert batch["TCS.NS"]["last_price"] == 4120.0


def test_hybrid_service_kite_live_historical_and_option_chain():
    kite = _make_kite_mock(installed=True, session_active=True)
    kite.resolve_instrument.return_value = {
        "symbol": "NSE:INFY",
        "matches": [{"instrument_token": 408065, "exchange": "NSE", "tradingsymbol": "INFY"}],
    }
    kite.get_historical_candles.return_value = {
        "candles": [
            ["2026-12-28T09:15:00+0530", 1490.0, 1510.0, 1485.0, 1500.0, 4200000],
            ["2026-12-29T09:15:00+0530", 1500.0, 1530.0, 1495.0, 1520.5, 5400100],
        ]
    }
    kite.get_option_chain.return_value = {
        "underlying": "NIFTY",
        "expiry": "2026-12-31",
        "spot": 24510.0,
        "window_pcr": 1.15,
        "rows": [{"strike": 24500.0, "atm": True, "call": {"oi": 1000}, "put": {"oi": 1150}}],
    }

    svc = HybridIndiaMarketService(kite_client=kite)
    bars = svc.get_historical_bars("NSE:INFY", interval="15m", days=10)
    assert len(bars) == 2
    assert bars[0]["source"] == "kite"
    assert bars[1]["close"] == 1520.5
    kite.get_historical_candles.assert_called_once()
    args, kwargs = kite.get_historical_candles.call_args
    assert args[0] == 408065
    assert args[1] == "15minute"

    chain = svc.get_option_chain("NIFTY", strikes=5)
    assert chain["ok"] is True
    assert chain["source"] == "kite"
    assert chain["window_pcr"] == 1.15


# ---------------------------------------------------------------------------
# Automatic yfinance Fallback (Missing / Expired Session)
# ---------------------------------------------------------------------------


def test_hybrid_service_yfinance_fallback_when_session_missing():
    kite = _make_kite_mock(installed=True, session_active=False)
    svc = HybridIndiaMarketService(kite_client=kite)

    st = svc.status()
    assert st["installed"] is True
    assert st["session_active"] is False
    assert st["mode"] == "yfinance 24/7 Fallback"
    assert "kite auth login" in st["login_hint"]

    df = _sample_yf_df()
    fake_ticker = SimpleNamespace(
        history=MagicMock(return_value=df),
        fast_info={"lastPrice": 4110.0, "previousClose": 4000.0, "lastVolume": 1900000},
    )

    with patch("tools.india_market.yf.Ticker", return_value=fake_ticker) as mock_yf:
        q = svc.get_quote("NSE:TCS")
        assert mock_yf.called
        assert q["kite_symbol"] == "NSE:TCS"
        assert q["yf_symbol"] == "TCS.NS"
        assert q["last_price"] == 4110.0
        assert q["prev_close"] == 4000.0
        assert q["change"] == 110.0
        assert q["currency"] == "INR"
        assert q["source"] == "yfinance_india"

        bars = svc.get_historical_bars("NSE:TCS", interval="1D", days=30)
        assert len(bars) == 2
        assert all(b["source"] == "yfinance_india" for b in bars)
        assert bars[-1]["close"] == 4100.0

    chain = svc.get_option_chain("NIFTY")
    assert chain == {
        "ok": False,
        "needs_login": True,
        "hint": "Run `kite auth login` in your terminal for live NFO/BFO option chains.",
        "underlying": "NIFTY",
    }


def test_hybrid_service_yfinance_fallback_on_kite_runtime_error():
    kite = _make_kite_mock(installed=True, session_active=True)
    kite.get_quote.side_effect = RuntimeError("session expired; run `kite auth login`")
    kite.get_option_chain.side_effect = RuntimeError("MissingSession: not logged in")

    svc = HybridIndiaMarketService(kite_client=kite)
    df = _sample_yf_df()
    fake_ticker = SimpleNamespace(history=MagicMock(return_value=df), fast_info=None)

    with patch("tools.india_market.yf.Ticker", return_value=fake_ticker):
        q = svc.get_quote("NSE:RELIANCE")
        assert q["source"] == "yfinance_india"
        assert q["last_price"] == 4100.0

    chain = svc.get_option_chain("BANKNIFTY")
    assert chain["ok"] is False
    assert chain["needs_login"] is True
    assert chain["underlying"] == "BANKNIFTY"


def test_hybrid_service_batch_quotes_yfinance_fallback():
    kite = _make_kite_mock(installed=False, session_active=False)
    svc = HybridIndiaMarketService(kite_client=kite)

    df = _sample_yf_df()
    multi = pd.concat({"TCS.NS": df, "INFY.NS": df}, axis=1)

    with patch("tools.india_market.yf.download", return_value=multi):
        res = svc.get_batch_quotes(["NSE:TCS", "NSE:INFY"])
        assert set(res.keys()) == {"NSE:TCS", "NSE:INFY"}
        assert res["NSE:TCS"]["source"] == "yfinance_india"
        assert res["NSE:INFY"]["last_price"] == 4100.0


# ---------------------------------------------------------------------------
# Offline Search Fallback
# ---------------------------------------------------------------------------


def test_search_instruments_kite_cache_and_builtin_fallback():
    # 1) Installed Kite cache path
    kite_ok = _make_kite_mock(installed=True, session_active=False)
    kite_ok.search_instruments.return_value = {
        "query": "infosys",
        "exchange": "NSE",
        "matches": [
            {"exchange": "NSE", "tradingsymbol": "INFY", "name": "INFOSYS", "instrument_token": 408065}
        ],
    }
    svc_ok = HybridIndiaMarketService(kite_client=kite_ok)
    rows = svc_ok.search_instruments("infosys", exchange="NSE", limit=5)
    assert len(rows) == 1
    assert rows[0]["tradingsymbol"] == "INFY"
    kite_ok.search_instruments.assert_called_once_with("infosys", exchange="NSE", limit=5)

    # 2) Uninstalled Kite -> built-in blue-chip NSE catalog filter
    kite_missing = _make_kite_mock(installed=False, session_active=False)
    svc_fb = HybridIndiaMarketService(kite_client=kite_missing)
    fb_rows = svc_fb.search_instruments("reliance", exchange="NSE", limit=5)
    assert len(fb_rows) == 1
    assert fb_rows[0]["tradingsymbol"] == "RELIANCE"
    assert fb_rows[0]["exchange"] == "NSE"

    bank_rows = svc_fb.search_instruments("BANK", exchange="NSE", limit=10)
    syms = {r["tradingsymbol"] for r in bank_rows}
    assert {"HDFCBANK", "ICICIBANK", "SBIN", "NIFTY BANK"}.issubset(syms)


# ---------------------------------------------------------------------------
# KiteMarketProvider (Terminal Adapter)
# ---------------------------------------------------------------------------


def test_kite_market_provider_ohlcv_bars_and_ticks():
    kite = _make_kite_mock(installed=True, session_active=True)
    kite.resolve_instrument.return_value = {"instrument_token": 2953217}
    kite.get_historical_candles.return_value = {
        "candles": [
            ["2026-12-28T09:15:00+0530", 4000.0, 4050.0, 3990.0, 4025.0, 1100000],
            ["2026-12-29T09:15:00+0530", 4030.0, 4120.0, 4020.0, 4100.0, 1500000],
        ]
    }
    kite.get_quote.return_value = {
        "NSE:TCS": {
            "last_price": 4105.0,
            "volume": 1550000,
            "timestamp": "2026-12-29T14:20:00+05:30",
            "ohlc": {"open": 4030.0, "high": 4120.0, "low": 4020.0, "close": 4025.0},
        }
    }

    svc = HybridIndiaMarketService(kite_client=kite)
    provider = KiteMarketProvider(market_service=svc)
    assert isinstance(provider, MarketDataProvider)

    async def _run():
        bars_resp = await provider.get_bars("TCS.NS", timeframe="1D", limit=100)
        tick = await provider.get_tick("TCS.NS")
        batch_ticks = await provider.get_batch_ticks(["NSE:TCS"])
        return bars_resp, tick, batch_ticks

    bars_resp, tick, batch_ticks = asyncio.run(_run())
    assert bars_resp["symbol"] == "NSE:TCS"
    assert bars_resp["timeframe"] == "1D"
    assert bars_resp["source"] == "kite"
    assert bars_resp["warnings"] == []
    assert len(bars_resp["bars"]) == 2
    assert all(isinstance(b, OHLCVBar) for b in bars_resp["bars"])
    assert bars_resp["bars"][-1].close == 4100.0
    assert bars_resp["bars"][-1].symbol == "NSE:TCS"

    assert isinstance(tick, TickEvent)
    assert tick.symbol == "NSE:TCS"
    assert tick.price == 4105.0
    assert tick.source == "kite"
    assert tick.asset_class == "equity"
    assert "NSE:TCS" in batch_ticks

    # Parse kite stream ticks JSON
    stream_ticks = provider.parse_tick_message(
        '{"ticks":[{"tradingsymbol":"NSE:NIFTY 50","last_price":24520.25,"volume":0,"timestamp":"2026-12-29T14:25:00+05:30"}]}'
    )
    assert len(stream_ticks) == 1
    assert stream_ticks[0].symbol == "NSE:NIFTY 50"
    assert stream_ticks[0].asset_class == "index"
    assert stream_ticks[0].source == "kite"


def test_kite_market_provider_yfinance_fallback_bars_and_ticks():
    kite = _make_kite_mock(installed=False, session_active=False)
    svc = HybridIndiaMarketService(kite_client=kite)
    provider = KiteMarketProvider(market_service=svc)

    df = _sample_yf_df()
    fake_ticker = SimpleNamespace(history=MagicMock(return_value=df), fast_info=None)

    async def _run():
        bars_resp = await provider.get_bars("NSE:RELIANCE", timeframe="1D", limit=50)
        tick = await provider.get_tick("NSE:RELIANCE")
        return bars_resp, tick

    with patch("tools.india_market.yf.Ticker", return_value=fake_ticker):
        bars_resp, tick = asyncio.run(_run())
        assert bars_resp["source"] == "yfinance_india"
        assert len(bars_resp["bars"]) == 2
        assert isinstance(bars_resp["bars"][0], OHLCVBar)

        assert isinstance(tick, TickEvent)
        assert tick.source == "yfinance_india"
        assert tick.price == 4100.0


def test_lazy_kite_cli_client_construction():
    from tools.kite_cli_client import KiteCLIClient

    svc = HybridIndiaMarketService()
    assert isinstance(svc.kite_client, KiteCLIClient)
