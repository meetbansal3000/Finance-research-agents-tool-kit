"""
tools/market_data_feed.py - Free US Equities & ETFs Market Data Feed,
Custom Timeframe Config, and RTH Data-Freshness Guards.

Primary source (when APCA_API_KEY_ID & APCA_API_SECRET_KEY are present in .env):
  - Alpaca Paper/IEX Market Data v2 bars API (feed=iex)

Free Fallback (always available without paid keys):
  - yfinance with share-class ticker normalization (BRK / BRK.B -> BRK-B),
    exponential backoff on HTTP 429, and canonical OHLCV normalization.

Scope: US Equities & ETFs only.
Safety: Enforces TRADING_MODE=paper and LIVE_TRADING_ENABLED=false.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd
import requests

try:
    from dotenv import load_dotenv

    load_dotenv(override=False)
except Exception:
    pass

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "chart_desk_config.json"

NY_TZ = ZoneInfo("America/New_York")
UTC_TZ = dt.timezone.utc

VALID_INTERVALS = ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1wk")
VALID_LOOKBACKS = ("1d", "5d", "1mo", "3mo", "6mo", "1y", "2y")

ALPACA_TIMEFRAME_MAP: Dict[str, str] = {
    "1m": "1Min",
    "5m": "5Min",
    "15m": "15Min",
    "30m": "30Min",
    "1h": "1Hour",
    "4h": "4Hour",
    "1d": "1Day",
    "1wk": "1Week",
}

LOOKBACK_DAYS_MAP: Dict[str, int] = {
    "1d": 1,
    "5d": 5,
    "1mo": 30,
    "3mo": 90,
    "6mo": 180,
    "1y": 365,
    "2y": 730,
}

_YF_SHARE_CLASS_ALIASES: Dict[str, str] = {
    "BRK": "BRK-B",
    "BRK.B": "BRK-B",
    "BRK-B": "BRK-B",
    "BRK.A": "BRK-A",
    "BRK-A": "BRK-A",
    "BF.B": "BF-B",
    "BF-B": "BF-B",
    "BF.A": "BF-A",
    "BF-A": "BF-A",
}

_DISALLOWED_NON_EQUITY_PATTERNS = (
    "=X",  # FX pairs
    "=F",  # Futures
    "-USD",  # Crypto
    "-EUR",
    "-BTC",
    "^",  # Indices
)


DEFAULT_CHART_DESK_CONFIG: Dict[str, Any] = {
    "trading_mode": "paper",
    "live_trading_enabled": False,
    "default_preset": "swing_trend",
    "rth_max_age_seconds": 180,
    "provider_priority": ["nvidia", "gemini", "openrouter", "custom_openai"],
    "valid_intervals": list(VALID_INTERVALS),
    "valid_lookbacks": list(VALID_LOOKBACKS),
    "presets": {
        "intraday_scalp": {
            "execution_tf": "5m",
            "trend_tf": "1h",
            "lookback": "5d",
            "start_date": None,
            "end_date": None,
        },
        "swing_trend": {
            "execution_tf": "1h",
            "trend_tf": "1d",
            "lookback": "3mo",
            "start_date": None,
            "end_date": None,
        },
        "position_macro": {
            "execution_tf": "1d",
            "trend_tf": "1wk",
            "lookback": "1y",
            "start_date": None,
            "end_date": None,
        },
    },
    "multi_timeframe_pairings": {
        "1m": "15m",
        "5m": "1h",
        "15m": "4h",
        "30m": "4h",
        "1h": "1d",
        "4h": "1wk",
        "1d": "1wk",
        "1wk": "1wk",
    },
    "ticker_overrides": {},
    "auto_paper_enabled": {},
}


class UnsupportedAssetError(ValueError):
    """Raised when a non-US-equity/ETF symbol is passed to the market data feed."""


def normalize_us_equity_ticker(ticker: str, target: str = "yfinance") -> str:
    """
    Validate and normalize a US Equity / ETF ticker symbol.

    - target="yfinance": normalizes share-class tickers (BRK, BRK.B -> BRK-B)
    - target="alpaca": normalizes share-class tickers (BRK, BRK-B -> BRK.B)
    Raises UnsupportedAssetError for crypto/FX/futures/index symbols.
    """
    raw = str(ticker or "").strip().upper()
    if not raw:
        raise UnsupportedAssetError("Ticker symbol cannot be empty.")

    for pat in _DISALLOWED_NON_EQUITY_PATTERNS:
        if pat in raw:
            raise UnsupportedAssetError(
                f"Symbol '{raw}' is not a US Equity or ETF (disallowed pattern '{pat}')."
            )

    if "/" in raw:
        raise UnsupportedAssetError(
            f"Symbol '{raw}' is not a US Equity or ETF (pair syntax '/' not supported)."
        )

    yf_sym = _YF_SHARE_CLASS_ALIASES.get(raw)
    if yf_sym is None:
        if "." in raw and len(raw) <= 7:
            base, suffix = raw.split(".", 1)
            if (
                1 <= len(base) <= 5
                and len(suffix) == 1
                and base.isalpha()
                and suffix.isalpha()
            ):
                yf_sym = f"{base}-{suffix}"
            else:
                raise UnsupportedAssetError(
                    f"Symbol '{raw}' does not match US Equity/ETF format."
                )
        elif "-" in raw and len(raw) <= 7:
            base, suffix = raw.split("-", 1)
            if (
                1 <= len(base) <= 5
                and len(suffix) == 1
                and base.isalpha()
                and suffix.isalpha()
            ):
                yf_sym = f"{base}-{suffix}"
            else:
                raise UnsupportedAssetError(
                    f"Symbol '{raw}' does not match US Equity/ETF format."
                )
        elif re.fullmatch(r"[A-Z]{1,5}", raw):
            yf_sym = raw
        else:
            raise UnsupportedAssetError(
                f"Symbol '{raw}' does not match US Equity/ETF format."
            )

    if target.lower() == "alpaca":
        return yf_sym.replace("-", ".")
    return yf_sym


def load_chart_desk_config(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load `config/chart_desk_config.json` merged with safe defaults."""
    cfg_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    base = copy.deepcopy(DEFAULT_CHART_DESK_CONFIG)
    if cfg_path.exists():
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(v, dict) and isinstance(base.get(k), dict):
                    base[k].update(v)
                else:
                    base[k] = v

    # Enforce paper safety flags
    base["trading_mode"] = "paper"
    base["live_trading_enabled"] = False
    if not isinstance(base.get("auto_paper_enabled"), dict):
        base["auto_paper_enabled"] = {}
    if not isinstance(base.get("ticker_overrides"), dict):
        base["ticker_overrides"] = {}
    return base


def save_chart_desk_config(
    config: Dict[str, Any], path: Optional[Path] = None
) -> Path:
    """Validate and persist `chart_desk_config.json`."""
    cfg_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    merged = copy.deepcopy(DEFAULT_CHART_DESK_CONFIG)
    merged.update(config or {})

    # Validate presets & ticker_overrides intervals/lookbacks
    for preset_name, preset in (merged.get("presets") or {}).items():
        if not isinstance(preset, dict):
            raise ValueError(f"Preset '{preset_name}' must be an object.")
        exec_tf = preset.get("execution_tf", "1h")
        trend_tf = preset.get("trend_tf", "1d")
        lb = preset.get("lookback", "3mo")
        if exec_tf not in VALID_INTERVALS:
            raise ValueError(f"Invalid execution_tf '{exec_tf}' in preset '{preset_name}'.")
        if trend_tf not in VALID_INTERVALS:
            raise ValueError(f"Invalid trend_tf '{trend_tf}' in preset '{preset_name}'.")
        if lb is not None and lb not in VALID_LOOKBACKS:
            raise ValueError(f"Invalid lookback '{lb}' in preset '{preset_name}'.")

    for sym, ov in (merged.get("ticker_overrides") or {}).items():
        if not isinstance(ov, dict):
            raise ValueError(f"Ticker override for '{sym}' must be an object.")
        for tf_key in ("interval", "execution_tf", "trend_tf"):
            if ov.get(tf_key) and ov[tf_key] not in VALID_INTERVALS:
                raise ValueError(f"Invalid {tf_key} '{ov[tf_key]}' for '{sym}'.")
        if ov.get("lookback") and ov["lookback"] not in VALID_LOOKBACKS:
            raise ValueError(f"Invalid lookback '{ov['lookback']}' for '{sym}'.")

    # Enforce paper-only safety defaults
    merged["trading_mode"] = "paper"
    merged["live_trading_enabled"] = False

    # Normalize auto_paper_enabled keys to boolean
    raw_auto = merged.get("auto_paper_enabled") or {}
    merged["auto_paper_enabled"] = {
        str(k).strip().upper(): bool(v) for k, v in raw_auto.items() if str(k).strip()
    }

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return cfg_path


def get_effective_ticker_timeframe(
    ticker: str,
    config: Optional[Dict[str, Any]] = None,
    preset_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve effective execution_tf, trend_tf, lookback, dates, and auto_paper_enabled."""
    cfg = config if config is not None else load_chart_desk_config()
    norm_yf = normalize_us_equity_ticker(ticker, target="yfinance")
    norm_alpaca = normalize_us_equity_ticker(ticker, target="alpaca")

    chosen_preset = preset_name or cfg.get("default_preset") or "swing_trend"
    preset = dict((cfg.get("presets") or {}).get(chosen_preset) or {})
    exec_tf = preset.get("execution_tf", "1h")
    trend_tf = preset.get(
        "trend_tf",
        (cfg.get("multi_timeframe_pairings") or {}).get(exec_tf, "1d"),
    )
    lookback = preset.get("lookback", "3mo")
    start_date = preset.get("start_date")
    end_date = preset.get("end_date")

    overrides = cfg.get("ticker_overrides") or {}
    ov = overrides.get(norm_yf) or overrides.get(norm_alpaca) or {}
    if ov:
        exec_tf = ov.get("execution_tf") or ov.get("interval") or exec_tf
        trend_tf = ov.get(
            "trend_tf",
            (cfg.get("multi_timeframe_pairings") or {}).get(exec_tf, trend_tf),
        )
        lookback = ov.get("lookback", lookback)
        start_date = ov.get("start_date", start_date)
        end_date = ov.get("end_date", end_date)

    auto_map = cfg.get("auto_paper_enabled") or {}
    auto_enabled = bool(
        auto_map.get(norm_yf, auto_map.get(norm_alpaca, False))
    )

    return {
        "ticker": norm_yf,
        "alpaca_ticker": norm_alpaca,
        "preset": chosen_preset,
        "execution_tf": exec_tf,
        "trend_tf": trend_tf,
        "lookback": lookback,
        "start_date": start_date,
        "end_date": end_date,
        "auto_paper_enabled": auto_enabled,
        "trading_mode": "paper",
        "live_trading_enabled": False,
    }


_INTERVAL_SECONDS = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
    "1wk": 604800,
}


def is_us_regular_market_hours(now_utc: Optional[dt.datetime] = None) -> bool:
    """Return True if `now_utc` falls within US Regular Trading Hours (09:30 to session close ET on NYSE trading days)."""
    from tools.market_calendar import is_nyse_trading_day, nyse_session_close_time

    current = now_utc or dt.datetime.now(UTC_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC_TZ)
    et = current.astimezone(NY_TZ)
    if not is_nyse_trading_day(et.date()):
        return False
    t = et.time()
    return dt.time(9, 30) <= t < nyse_session_close_time(et.date())


def check_bar_freshness(
    df: Optional[pd.DataFrame],
    interval: str,
    now_utc: Optional[dt.datetime] = None,
    max_age_seconds: int = 180,
) -> Dict[str, Any]:
    """
    Verify OHLCV bar freshness.

    During regular US market hours (09:30-close America/New_York on NYSE trading days),
    reject bars older than `max_age_seconds` (default 180s), EXCEPT:
    - Daily/weekly bars matching the prior NYSE trading session during RTH.
    - Intraday bars inside the opening interval grace window (`09:30` to `09:30 + bar_sec + max_age_seconds`)
      when the latest bar cleanly belongs to the previous NYSE trading session close.
    """
    from tools.market_calendar import nyse_session_close_time, previous_nyse_trading_day

    current = now_utc or dt.datetime.now(UTC_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC_TZ)

    in_rth = is_us_regular_market_hours(current)
    if df is None or df.empty:
        return {
            "ok": False,
            "is_fresh": False,
            "status": "STALE_DATA",
            "is_rth": in_rth,
            "interval": interval,
            "age_seconds": None,
            "max_age_seconds": int(max_age_seconds),
            "last_bar_utc": None,
            "reason": "Empty OHLCV dataframe.",
        }

    idx = df.index
    if not isinstance(idx, pd.DatetimeIndex):
        if "timestamp" in df.columns:
            last_ts = pd.to_datetime(df["timestamp"].iloc[-1], utc=True)
        elif "Datetime" in df.columns:
            last_ts = pd.to_datetime(df["Datetime"].iloc[-1], utc=True)
        else:
            return {
                "ok": False,
                "is_fresh": False,
                "status": "STALE_DATA",
                "is_rth": in_rth,
                "interval": interval,
                "age_seconds": None,
                "max_age_seconds": int(max_age_seconds),
                "last_bar_utc": None,
                "reason": "DataFrame lacks DatetimeIndex or timestamp column.",
            }
    else:
        last_ts = pd.Timestamp(idx[-1])
        if last_ts.tzinfo is None:
            last_ts = last_ts.tz_localize(UTC_TZ)
        else:
            last_ts = last_ts.tz_convert(UTC_TZ)

    age_seconds = (current - last_ts.to_pydatetime()).total_seconds()
    is_stale = in_rth and age_seconds > float(max_age_seconds)
    session_open_note = False
    if is_stale:
        et_now = current.astimezone(NY_TZ)
        et_last = last_ts.to_pydatetime().astimezone(NY_TZ)
        prev_day = previous_nyse_trading_day(et_now.date())
        bar_sec = int(_INTERVAL_SECONDS.get(interval, 3600))
        if interval in ("1d", "1wk"):
            if et_last.date() >= prev_day:
                is_stale = False
                session_open_note = True
        else:
            open_dt = dt.datetime.combine(et_now.date(), dt.time(9, 30), tzinfo=NY_TZ)
            opening_grace_end = open_dt + dt.timedelta(seconds=bar_sec + int(max_age_seconds))
            if open_dt <= et_now <= opening_grace_end:
                prev_close_dt = dt.datetime.combine(prev_day, nyse_session_close_time(prev_day), tzinfo=NY_TZ)
                min_valid_prev_bar = prev_close_dt - dt.timedelta(seconds=max(bar_sec, 3600))
                if et_last >= min_valid_prev_bar:
                    is_stale = False
                    session_open_note = True

    if is_stale:
        return {
            "ok": False,
            "is_fresh": False,
            "status": "STALE_DATA",
            "is_rth": True,
            "interval": interval,
            "age_seconds": round(age_seconds, 2),
            "max_age_seconds": int(max_age_seconds),
            "last_bar_utc": last_ts.isoformat(),
            "reason": (
                f"Latest {interval} bar is {age_seconds:.1f}s old during RTH "
                f"(exceeds {max_age_seconds}s limit)."
            ),
        }

    return {
        "ok": True,
        "is_fresh": True,
        "status": "FRESH" if in_rth else "OFF_HOURS",
        "is_rth": in_rth,
        "interval": interval,
        "age_seconds": round(age_seconds, 2),
        "max_age_seconds": int(max_age_seconds),
        "last_bar_utc": last_ts.isoformat(),
        "reason": (
            "Opening session grace window accepted prior NYSE close bar."
            if session_open_note
            else ("Data is within freshness threshold." if in_rth else "Outside regular US market hours.")
        ),
    }


def _normalize_ohlcv_df(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize OHLCV columns to canonical Open/High/Low/Close/Volume with UTC DatetimeIndex."""
    if df is None or df.empty:
        return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])

    out = df.copy()
    if isinstance(out.columns, pd.MultiIndex):
        out.columns = [c[0] for c in out.columns]

    rename_map = {}
    for col in out.columns:
        low = str(col).strip().lower()
        if low in ("o", "open"):
            rename_map[col] = "Open"
        elif low in ("h", "high"):
            rename_map[col] = "High"
        elif low in ("l", "low"):
            rename_map[col] = "Low"
        elif low in ("c", "close", "adj close"):
            if "Close" not in rename_map.values():
                rename_map[col] = "Close"
        elif low in ("v", "volume"):
            rename_map[col] = "Volume"
    out = out.rename(columns=rename_map)

    if not isinstance(out.index, pd.DatetimeIndex):
        for ts_col in ("timestamp", "t", "Datetime", "Date"):
            if ts_col in out.columns:
                out.index = pd.to_datetime(out[ts_col], utc=True)
                break
    else:
        if out.index.tzinfo is None:
            out.index = out.index.tz_localize(UTC_TZ)
        else:
            out.index = out.index.tz_convert(UTC_TZ)

    required = ["Open", "High", "Low", "Close", "Volume"]
    for col in required:
        if col not in out.columns:
            out[col] = 0.0
    out = out[required].dropna(subset=["Close"]).sort_index()
    out.index.name = "Datetime"
    return out


def _resolve_date_bounds(
    lookback: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
    now_utc: Optional[dt.datetime] = None,
) -> Tuple[dt.datetime, dt.datetime]:
    end_dt = (
        pd.Timestamp(end_date, tz=UTC_TZ).to_pydatetime()
        if end_date
        else (now_utc or dt.datetime.now(UTC_TZ))
    )
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=UTC_TZ)

    if start_date:
        start_dt = pd.Timestamp(start_date, tz=UTC_TZ).to_pydatetime()
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=UTC_TZ)
    else:
        days = LOOKBACK_DAYS_MAP.get(lookback or "3mo", 90)
        start_dt = end_dt - dt.timedelta(days=days)
    return start_dt, end_dt


def _alpaca_keys_present() -> Tuple[str, str]:
    key_id = (os.environ.get("APCA_API_KEY_ID") or "").strip()
    secret = (os.environ.get("APCA_API_SECRET_KEY") or "").strip()
    return key_id, secret


def fetch_alpaca_iex_bars(
    ticker: str,
    interval: str = "1h",
    lookback: str = "3mo",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    timeout: float = 15.0,
    now_utc: Optional[dt.datetime] = None,
) -> pd.DataFrame:
    """Fetch free IEX bars from Alpaca Data v2 API."""
    key_id, secret = _alpaca_keys_present()
    if not (key_id and secret):
        raise RuntimeError("Alpaca API keys not configured.")

    alpaca_sym = normalize_us_equity_ticker(ticker, target="alpaca")
    tf = ALPACA_TIMEFRAME_MAP.get(interval)
    if not tf:
        raise ValueError(f"Unsupported interval '{interval}' for Alpaca bars.")

    start_dt, end_dt = _resolve_date_bounds(lookback, start_date, end_date, now_utc=now_utc)
    url = f"https://data.alpaca.markets/v2/stocks/{alpaca_sym}/bars"
    headers = {
        "APCA-API-KEY-ID": key_id,
        "APCA-API-SECRET-KEY": secret,
    }
    params = {
        "timeframe": tf,
        "start": start_dt.isoformat(),
        "end": end_dt.isoformat(),
        "limit": 10000,
        "adjustment": "split",
        "feed": "iex",
    }
    resp = requests.get(url, headers=headers, params=params, timeout=timeout)
    if resp.status_code == 429:
        raise RuntimeError("Alpaca HTTP 429 rate limit exceeded.")
    resp.raise_for_status()
    payload = resp.json() or {}
    bars = payload.get("bars") or []
    if not bars:
        return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])

    df = pd.DataFrame(bars)
    df["timestamp"] = pd.to_datetime(df["t"], utc=True)
    df = df.set_index("timestamp").rename(
        columns={"o": "Open", "h": "High", "l": "Low", "c": "Close", "v": "Volume"}
    )
    return _normalize_ohlcv_df(df)


def fetch_yfinance_bars(
    ticker: str,
    interval: str = "1h",
    lookback: str = "3mo",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    max_retries: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> pd.DataFrame:
    """
    Fetch free OHLCV bars from yfinance with share-class normalization and
    exponential backoff on HTTP 429. Resamples 1h -> 4h when interval == '4h'.
    """
    import yfinance as yf

    if interval not in VALID_INTERVALS:
        raise ValueError(f"Unsupported interval '{interval}'.")

    yf_sym = normalize_us_equity_ticker(ticker, target="yfinance")
    yf_interval = "1h" if interval == "4h" else interval

    last_err: Optional[Exception] = None
    df = pd.DataFrame()
    for attempt in range(max_retries):
        try:
            tkr = yf.Ticker(yf_sym)
            if start_date or end_date:
                df = tkr.history(
                    start=start_date,
                    end=end_date,
                    interval=yf_interval,
                    auto_adjust=True,
                )
            else:
                df = tkr.history(
                    period=lookback or "3mo",
                    interval=yf_interval,
                    auto_adjust=True,
                )
            break
        except Exception as exc:
            last_err = exc
            msg = str(exc).lower()
            if "429" in msg or "too many requests" in msg or "rate" in msg:
                if attempt < max_retries - 1:
                    sleep_fn(2.0**attempt)
                    continue
            raise
    else:
        if last_err is not None:
            raise last_err

    norm = _normalize_ohlcv_df(df)
    if interval == "4h" and not norm.empty:
        norm = (
            norm.resample("4h")
            .agg(
                {
                    "Open": "first",
                    "High": "max",
                    "Low": "min",
                    "Close": "last",
                    "Volume": "sum",
                }
            )
            .dropna(subset=["Close"])
        )
    return norm


def fetch_us_equity_bars(
    ticker: str,
    interval: str = "1h",
    lookback: str = "3mo",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    *,
    check_freshness: bool = True,
    max_age_seconds: int = 180,
    now_utc: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """
    Fetch US Equity/ETF OHLCV bars using Alpaca IEX (if keys present) with
    automatic yfinance fallback, plus RTH freshness check.
    """
    norm_ticker = normalize_us_equity_ticker(ticker, target="yfinance")
    key_id, secret = _alpaca_keys_present()

    source = "yfinance"
    df = pd.DataFrame()
    alpaca_error: Optional[str] = None

    if key_id and secret:
        try:
            df_iex = fetch_alpaca_iex_bars(
                norm_ticker,
                interval=interval,
                lookback=lookback,
                start_date=start_date,
                end_date=end_date,
                now_utc=now_utc,
            )
            if not df_iex.empty:
                iex_stale = (
                    check_freshness
                    and not check_bar_freshness(
                        df_iex,
                        interval=interval,
                        now_utc=now_utc,
                        max_age_seconds=max_age_seconds,
                    ).get("ok", True)
                )
                if not iex_stale:
                    df = df_iex
                    source = "alpaca_iex"
                else:
                    alpaca_error = "Alpaca IEX bars stale; falling back to yfinance."
                    logger.info("%s (%s %s)", alpaca_error, norm_ticker, interval)
        except Exception as exc:
            alpaca_error = str(exc)
            logger.warning(
                "Alpaca IEX bars failed for %s (%s); falling back to yfinance.",
                norm_ticker,
                alpaca_error,
            )

    if df.empty:
        df = fetch_yfinance_bars(
            norm_ticker,
            interval=interval,
            lookback=lookback,
            start_date=start_date,
            end_date=end_date,
        )
        source = "yfinance"

    freshness = (
        check_bar_freshness(
            df,
            interval=interval,
            now_utc=now_utc,
            max_age_seconds=max_age_seconds,
        )
        if check_freshness
        else {"ok": True, "status": "UNCHECKED", "is_fresh": True}
    )

    return {
        "ok": bool(not df.empty and freshness.get("ok", True)),
        "ticker": norm_ticker,
        "interval": interval,
        "source": source,
        "alpaca_error": alpaca_error,
        "bars": df,
        "freshness": freshness,
        "trading_mode": "paper",
        "live_trading_enabled": False,
    }
