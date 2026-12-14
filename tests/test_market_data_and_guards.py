"""
tests/test_market_data_and_guards.py - Offline tests for market_data_feed.py,
chart_desk_config.json, RTH freshness guard, and strict_cloud storage guard.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

import data.storage as storage_mod
from data.storage import StorageUnavailableError, get_storage
from tools.market_data_feed import (
    UnsupportedAssetError,
    check_bar_freshness,
    get_effective_ticker_timeframe,
    load_chart_desk_config,
    normalize_us_equity_ticker,
    save_chart_desk_config,
)

NY_TZ = ZoneInfo("America/New_York")
UTC_TZ = dt.timezone.utc


def test_us_equity_ticker_normalization_and_asset_guard() -> None:
    assert normalize_us_equity_ticker("brk", target="yfinance") == "BRK-B"
    assert normalize_us_equity_ticker("BRK.B", target="yfinance") == "BRK-B"
    assert normalize_us_equity_ticker("BRK-B", target="alpaca") == "BRK.B"
    assert normalize_us_equity_ticker(" aapl ", target="yfinance") == "AAPL"
    assert normalize_us_equity_ticker("SPY", target="alpaca") == "SPY"

    for non_equity in ("BTC-USD", "EURUSD=X", "ES=F", "^GSPC", "ETH/USD", ""):
        with pytest.raises(UnsupportedAssetError):
            normalize_us_equity_ticker(non_equity)


def test_custom_timeframe_config_load_save_and_overrides(tmp_path: Path) -> None:
    cfg_path = tmp_path / "chart_desk_config.json"
    cfg = load_chart_desk_config(cfg_path)
    assert cfg["trading_mode"] == "paper"
    assert cfg["live_trading_enabled"] is False

    cfg["ticker_overrides"]["NVDA"] = {
        "execution_tf": "15m",
        "trend_tf": "4h",
        "lookback": "1mo",
    }
    cfg["auto_paper_enabled"]["AAPL"] = True
    save_chart_desk_config(cfg, cfg_path)

    reloaded = load_chart_desk_config(cfg_path)
    assert reloaded["trading_mode"] == "paper"
    assert reloaded["live_trading_enabled"] is False

    nvda_eff = get_effective_ticker_timeframe("NVDA", config=reloaded)
    assert nvda_eff["execution_tf"] == "15m"
    assert nvda_eff["trend_tf"] == "4h"
    assert nvda_eff["lookback"] == "1mo"
    # Default auto_paper_enabled is False when not explicitly set
    assert nvda_eff["auto_paper_enabled"] is False

    aapl_eff = get_effective_ticker_timeframe("AAPL", config=reloaded)
    assert aapl_eff["auto_paper_enabled"] is True


def test_rth_three_minute_freshness_guard() -> None:
    # Monday 2026-12-14 11:00 AM America/New_York (RTH)
    rth_now = dt.datetime(2026, 12, 14, 11, 0, tzinfo=NY_TZ).astimezone(UTC_TZ)

    # 4 minutes old -> STALE_DATA
    stale_ts = rth_now - dt.timedelta(minutes=4)
    stale_df = pd.DataFrame(
        {"Open": [100.0], "High": [101.0], "Low": [99.0], "Close": [100.5], "Volume": [1000]},
        index=pd.DatetimeIndex([stale_ts], name="Datetime"),
    )
    stale_res = check_bar_freshness(stale_df, interval="1m", now_utc=rth_now, max_age_seconds=180)
    assert stale_res["ok"] is False
    assert stale_res["status"] == "STALE_DATA"
    assert stale_res["is_rth"] is True
    assert stale_res["age_seconds"] == 240.0

    # 90 seconds old -> FRESH
    fresh_ts = rth_now - dt.timedelta(seconds=90)
    fresh_df = pd.DataFrame(
        {"Open": [100.0], "High": [101.0], "Low": [99.0], "Close": [100.5], "Volume": [1000]},
        index=pd.DatetimeIndex([fresh_ts], name="Datetime"),
    )
    fresh_res = check_bar_freshness(fresh_df, interval="1m", now_utc=rth_now, max_age_seconds=180)
    assert fresh_res["ok"] is True
    assert fresh_res["status"] == "FRESH"
    assert fresh_res["is_rth"] is True

    # Outside RTH (Monday 20:00 ET) -> OFF_HOURS (allowed)
    after_hours = dt.datetime(2026, 12, 14, 20, 0, tzinfo=NY_TZ).astimezone(UTC_TZ)
    off_res = check_bar_freshness(stale_df, interval="1d", now_utc=after_hours, max_age_seconds=180)
    assert off_res["ok"] is True
    assert off_res["status"] == "OFF_HOURS"
    assert off_res["is_rth"] is False


def test_get_storage_strict_cloud_fails_closed_when_supabase_unreachable(monkeypatch) -> None:
    storage_mod._reset_storage_cache()
    monkeypatch.setenv("SUPABASE_URL", "https://example-project.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "dummy-service-key")
    monkeypatch.setattr(storage_mod, "_check_supabase_reachable", lambda url, key, tenant_id: None)

    with pytest.raises(StorageUnavailableError):
        get_storage(strict_cloud=True)

    # Non-strict mode still falls back to SQLite cleanly
    backend = get_storage(strict_cloud=False)
    assert backend.backend_name == "Local SQLite"
    storage_mod._reset_storage_cache()
