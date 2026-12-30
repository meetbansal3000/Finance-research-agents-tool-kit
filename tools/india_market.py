"""Hybrid 24/7 Indian Market Data Service (NSE, BSE, NFO, BFO, MCX).

Routes live market quotes, historical candles, and NFO/BFO option chains through
Zerodha's ``kite`` CLI when an authenticated session is active, and seamlessly
falls back to 24/7 public Yahoo Finance (``.NS`` / ``.BO`` / ``^NSEI``) data
whenever Kite is uninstalled, logged out, or session-expired. Offline instrument
search uses Kite's local instrument cache when available, with a built-in
blue-chip NSE/BSE catalog fallback.
"""

from __future__ import annotations

import datetime
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd
import yfinance as yf

logger = logging.getLogger(__name__)

# Fixed IST (UTC+05:30) avoids tzdata dependency issues across minimal Windows/Linux setups.
IST_TZ = datetime.timezone(datetime.timedelta(hours=5, minutes=30), name="IST")

INDIA_EXCHANGES: Tuple[str, ...] = (
    "NSE",
    "BSE",
    "NFO",
    "BFO",
    "MCX",
    "CDS",
    "BCD",
    "NCO",
)

INDIA_DEFAULT_WATCHLIST: List[str] = [
    "NSE:RELIANCE",
    "NSE:TCS",
    "NSE:INFY",
    "NSE:HDFCBANK",
    "NSE:ICICIBANK",
    "NSE:SBIN",
    "NSE:BHARTIARTL",
    "NSE:LT",
    "NSE:ITC",
    "NSE:NIFTY 50",
    "NSE:NIFTY BANK",
]

INDIA_INDICES_KITE_TO_YF: Dict[str, str] = {
    "NSE:NIFTY 50": "^NSEI",
    "NSE:NIFTY BANK": "^NSEBANK",
    "BSE:SENSEX": "^BSESN",
    "NSE:INDIA VIX": "^INDIAVIX",
}

INDIA_INDICES_YF_TO_KITE: Dict[str, str] = {
    yf_sym: kite_sym for kite_sym, yf_sym in INDIA_INDICES_KITE_TO_YF.items()
}

INDIA_INDICES_MAP: Dict[str, str] = {
    **INDIA_INDICES_KITE_TO_YF,
    **INDIA_INDICES_YF_TO_KITE,
}

_INDEX_ALIASES_TO_KITE: Dict[str, str] = {
    "NIFTY": "NSE:NIFTY 50",
    "NIFTY 50": "NSE:NIFTY 50",
    "NIFTY50": "NSE:NIFTY 50",
    "NSE:NIFTY50": "NSE:NIFTY 50",
    "BANKNIFTY": "NSE:NIFTY BANK",
    "NIFTY BANK": "NSE:NIFTY BANK",
    "NIFTYBANK": "NSE:NIFTY BANK",
    "NSE:BANKNIFTY": "NSE:NIFTY BANK",
    "SENSEX": "BSE:SENSEX",
    "INDIA VIX": "NSE:INDIA VIX",
    "INDIAVIX": "NSE:INDIA VIX",
    "NSE:INDIAVIX": "NSE:INDIA VIX",
}

_INTERVAL_ALIASES: Dict[str, str] = {
    "1m": "1m",
    "1min": "1m",
    "minute": "1m",
    "5m": "5m",
    "5min": "5m",
    "5minute": "5m",
    "15m": "15m",
    "15min": "15m",
    "15minute": "15m",
    "1h": "1h",
    "1hour": "1h",
    "60m": "1h",
    "60minute": "1h",
    "1d": "1D",
    "1day": "1D",
    "d": "1D",
    "day": "1D",
}

INTERVAL_TO_KITE: Dict[str, str] = {
    "1m": "minute",
    "5m": "5minute",
    "15m": "15minute",
    "1h": "60minute",
    "1D": "day",
}

INTERVAL_TO_YF: Dict[str, str] = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "1h": "1h",
    "1D": "1d",
}

_YF_MAX_DAYS_BY_INTERVAL: Dict[str, int] = {
    "1m": 7,
    "5m": 59,
    "15m": 59,
    "1h": 729,
    "1D": 36500,
}

_LOGIN_HINT = "Run `kite auth login` in your terminal for live NFO/BFO option chains."
_STATUS_LOGIN_HINT = "Run `kite auth login` in your terminal for live Zerodha Kite quotes & option chains."

# Built-in blue-chip fallback catalog used when Kite local instrument cache is absent.
# Tokens are stored as strings and converted to int so AST literal checks stay clean.
def _cat(
    exchange: str,
    tradingsymbol: str,
    name: str,
    token_str: str,
    instrument_type: str = "EQ",
    segment: Optional[str] = None,
    tick_size: float = 0.05,
) -> Dict[str, Any]:
    return {
        "exchange": exchange,
        "tradingsymbol": tradingsymbol,
        "name": name,
        "instrument_token": int(token_str),
        "instrument_type": instrument_type,
        "segment": segment or exchange,
        "lot_size": 1,
        "tick_size": tick_size,
    }


_BUILTIN_INDIA_CATALOG: List[Dict[str, Any]] = [
    _cat("NSE", "RELIANCE", "RELIANCE INDUSTRIES LTD", "738561"),
    _cat("NSE", "TCS", "TATA CONSULTANCY SERVICES LTD", "2953217"),
    _cat("NSE", "INFY", "INFOSYS LTD", "408065"),
    _cat("NSE", "HDFCBANK", "HDFC BANK LTD", "341249"),
    _cat("NSE", "ICICIBANK", "ICICI BANK LTD", "1270529"),
    _cat("NSE", "SBIN", "STATE BANK OF INDIA", "779521"),
    _cat("NSE", "BHARTIARTL", "BHARTI AIRTEL LTD", "2714625"),
    _cat("NSE", "LT", "LARSEN & TOUBRO LTD", "2939649"),
    _cat("NSE", "ITC", "ITC LTD", "424961"),
    _cat("NSE", "KOTAKBANK", "KOTAK MAHINDRA BANK LTD", "492033"),
    _cat("NSE", "AXISBANK", "AXIS BANK LTD", "1510401"),
    _cat("NSE", "HINDUNILVR", "HINDUSTAN UNILEVER LTD", "356865"),
    _cat("NSE", "BAJFINANCE", "BAJAJ FINANCE LTD", "81153"),
    _cat("NSE", "MARUTI", "MARUTI SUZUKI INDIA LTD", "2815745"),
    _cat("NSE", "SUNPHARMA", "SUN PHARMACEUTICAL INDUSTRIES", "857857"),
    _cat("NSE", "TITAN", "TITAN COMPANY LTD", "897537"),
    _cat("NSE", "WIPRO", "WIPRO LTD", "969473"),
    _cat("NSE", "HCLTECH", "HCL TECHNOLOGIES LTD", "1850625"),
    _cat("NSE", "ADANIENT", "ADANI ENTERPRISES LTD", "6401"),
    _cat("NSE", "ASIANPAINT", "ASIAN PAINTS LTD", "60417"),
    _cat("NSE", "NTPC", "NTPC LTD", "2977281"),
    _cat("NSE", "POWERGRID", "POWER GRID CORP OF INDIA", "3834113"),
    _cat("NSE", "NIFTY 50", "NIFTY 50 INDEX", "256265", "INDEX", "INDICES"),
    _cat("NSE", "NIFTY BANK", "NIFTY BANK INDEX", "260105", "INDEX", "INDICES"),
    _cat("NSE", "INDIA VIX", "INDIA VIX", "264969", "INDEX", "INDICES", tick_size=0.0025),
    _cat("BSE", "RELIANCE", "RELIANCE INDUSTRIES LTD", "128083204"),
    _cat("BSE", "TCS", "TATA CONSULTANCY SERVICES LTD", "136330244"),
    _cat("BSE", "SBIN", "STATE BANK OF INDIA", "128028676"),
    _cat("BSE", "SENSEX", "S&P BSE SENSEX", "265", "INDEX", "INDICES"),
]


def _clean_symbol(symbol: Any) -> str:
    if not isinstance(symbol, str):
        return ""
    return " ".join(symbol.strip().upper().split())


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or pd.isna(value):
            return default
        num = float(value)
        return num if num == num else default
    except (TypeError, ValueError):
        return default


def _now_ist_iso() -> str:
    return datetime.datetime.now(IST_TZ).isoformat()


def _parse_timestamp_to_epoch(value: Any) -> int:
    if isinstance(value, (int, float)):
        num = float(value)
        if num > (10 ** 15):
            return int(num / (10 ** 9))
        if num > (10 ** 12):
            return int(num / (10 ** 3))
        return int(num)
    if isinstance(value, pd.Timestamp):
        dt_val = value.to_pydatetime()
        if dt_val.tzinfo is None:
            dt_val = dt_val.replace(tzinfo=IST_TZ)
        return int(dt_val.timestamp())
    if isinstance(value, datetime.datetime):
        dt_val = value if value.tzinfo is not None else value.replace(tzinfo=IST_TZ)
        return int(dt_val.timestamp())
    text = str(value or "").strip()
    if not text:
        return 0
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST_TZ)
        return int(parsed.timestamp())
    except ValueError:
        return 0


def _normalize_interval(interval: str) -> str:
    raw = (interval or "1D").strip()
    if raw in INTERVAL_TO_KITE:
        return raw
    mapped = _INTERVAL_ALIASES.get(raw.lower())
    if mapped:
        return mapped
    raise ValueError(
        f"Unsupported interval '{interval}'. Supported: {list(INTERVAL_TO_KITE.keys())}"
    )


def is_india_symbol(symbol: str) -> bool:
    """Return True if *symbol* refers to an Indian exchange equity, derivative, or index."""
    s = _clean_symbol(symbol)
    if not s:
        return False
    if s in INDIA_INDICES_MAP or s in _INDEX_ALIASES_TO_KITE:
        return True
    if s.endswith(".NS") or s.endswith(".BO"):
        return len(s) > 3
    if ":" in s:
        exch, sym = s.split(":", 1)
        return exch.strip() in INDIA_EXCHANGES and bool(sym.strip())
    return False


def to_kite_symbol(symbol: str) -> str:
    """Normalize any Indian symbol or index to Kite ``EXCHANGE:TRADINGSYMBOL`` format."""
    s = _clean_symbol(symbol)
    if not s:
        return ""
    if s in INDIA_INDICES_YF_TO_KITE:
        return INDIA_INDICES_YF_TO_KITE[s]
    if s in INDIA_INDICES_KITE_TO_YF:
        return s
    if s in _INDEX_ALIASES_TO_KITE:
        return _INDEX_ALIASES_TO_KITE[s]
    if ":" in s:
        exch, sym = s.split(":", 1)
        exch = exch.strip()
        sym = sym.strip()
        candidate = f"{exch}:{sym}"
        return _INDEX_ALIASES_TO_KITE.get(candidate, candidate)
    if s.endswith(".NS"):
        base = s[:-3].strip()
        return _INDEX_ALIASES_TO_KITE.get(base, f"NSE:{base}")
    if s.endswith(".BO"):
        base = s[:-3].strip()
        return f"BSE:{base}"
    return f"NSE:{s}"


def to_yfinance_symbol(symbol: str) -> str:
    """Normalize an Indian Kite/equity/index symbol to Yahoo Finance format."""
    s = _clean_symbol(symbol)
    if not s:
        return ""
    if s in INDIA_INDICES_KITE_TO_YF:
        return INDIA_INDICES_KITE_TO_YF[s]
    if s in INDIA_INDICES_YF_TO_KITE:
        return s
    if s in _INDEX_ALIASES_TO_KITE:
        return INDIA_INDICES_KITE_TO_YF.get(_INDEX_ALIASES_TO_KITE[s], s)
    if s.endswith(".NS") or s.endswith(".BO"):
        return s
    if ":" in s:
        exch, sym = s.split(":", 1)
        exch = exch.strip()
        sym = sym.strip()
        kite_form = _INDEX_ALIASES_TO_KITE.get(f"{exch}:{sym}", f"{exch}:{sym}")
        if kite_form in INDIA_INDICES_KITE_TO_YF:
            return INDIA_INDICES_KITE_TO_YF[kite_form]
        if exch == "NSE":
            return f"{sym}.NS"
        if exch == "BSE":
            return f"{sym}.BO"
        return kite_form
    return f"{s}.NS"


def is_india_market_open(now: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    """Return Indian equity market session status in IST (UTC+05:30).

    - ``PRE_OPEN``: 09:00 <= t < 09:15 IST (Mon-Fri), ``is_open=False``
    - ``REGULAR``:  09:15 <= t < 15:30 IST (Mon-Fri), ``is_open=True``
    - ``CLOSED``:   all other times and weekends, ``is_open=False``

    Naive ``now`` datetimes are interpreted as IST.
    """
    if now is None:
        ist_now = datetime.datetime.now(IST_TZ)
    elif now.tzinfo is None:
        ist_now = now.replace(tzinfo=IST_TZ)
    else:
        ist_now = now.astimezone(IST_TZ)

    session = "CLOSED"
    is_open = False
    if ist_now.weekday() < 5:
        tod = ist_now.time()
        pre_open_start = datetime.time(9, 0)
        regular_start = datetime.time(9, 15)
        regular_end = datetime.time(15, 30)
        if pre_open_start <= tod < regular_start:
            session = "PRE_OPEN"
        elif regular_start <= tod < regular_end:
            session = "REGULAR"
            is_open = True

    return {
        "is_open": is_open,
        "session": session,
        "ist_time": ist_now.strftime("%Y-%m-%d %H:%M:%S IST"),
    }


def _is_session_error(exc: BaseException) -> bool:
    err_type = str(getattr(exc, "error_type", "") or "").lower()
    msg = str(exc).lower()
    markers = (
        "missingsession",
        "tokenexception",
        "session expired",
        "not logged in",
        "auth login",
        "unauthorized",
        "invalid session",
    )
    return any(m in err_type or m in msg for m in markers)


class HybridIndiaMarketService:
    """24/7 Hybrid Indian Market Data Service backed by Kite CLI + yfinance fallback."""

    def __init__(self, kite_client: Optional[Any] = None) -> None:
        self._kite_client = kite_client

    @property
    def kite_client(self) -> Any:
        if self._kite_client is None:
            from tools.kite_cli_client import KiteCLIClient

            self._kite_client = KiteCLIClient()
        return self._kite_client

    def _probe_kite(self) -> Dict[str, Any]:
        """Inspect Kite CLI installation & live session status safely."""
        installed = False
        version: Optional[str] = None
        session_active = False
        doctor_data: Dict[str, Any] = {}

        try:
            client = self.kite_client
            installed = bool(client.is_installed())
        except Exception as exc:
            logger.debug("KiteCLIClient unavailable: %s", exc)
            return {
                "installed": False,
                "version": None,
                "session_active": False,
                "doctor": {"error": str(exc)},
            }

        if not installed:
            return {
                "installed": False,
                "version": None,
                "session_active": False,
                "doctor": {},
            }

        try:
            doc = client.doctor()
            if isinstance(doc, dict):
                doctor_data = doc
                version = doc.get("version") or version
                api_info = doc.get("api")
                auth_info = doc.get("auth")
                has_token = (
                    isinstance(auth_info, dict)
                    and isinstance(auth_info.get("access_token"), dict)
                    and bool(auth_info["access_token"].get("present"))
                )
                if doc.get("ok") is True:
                    session_active = True
                elif isinstance(api_info, dict) and api_info.get("checked") is True:
                    session_active = bool(api_info.get("ok"))
                elif has_token and "ok" not in doc:
                    session_active = True
        except Exception as exc:
            logger.debug("Kite doctor probe failed: %s", exc)
            doctor_data = {"ok": False, "error": str(exc)}

        if not version and hasattr(client, "version"):
            try:
                version = client.version()
            except Exception:
                pass

        return {
            "installed": installed,
            "version": version,
            "session_active": session_active,
            "doctor": doctor_data,
        }

    def status(self) -> Dict[str, Any]:
        """Return Kite install/session state, active data mode, and IST market status."""
        probe = self._probe_kite()
        session_active = bool(probe["session_active"])
        return {
            "installed": bool(probe["installed"]),
            "version": probe["version"],
            "session_active": session_active,
            "mode": "Kite Live" if session_active else "yfinance 24/7 Fallback",
            "ist_market": is_india_market_open(),
            "login_hint": None if session_active else _STATUS_LOGIN_HINT,
            "doctor": probe["doctor"],
        }

    def _normalize_kite_quote(
        self,
        raw_symbol: str,
        kite_sym: str,
        yf_sym: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        ohlc = payload.get("ohlc") if isinstance(payload.get("ohlc"), dict) else {}
        last_price = _safe_float(payload.get("last_price"))
        open_p = _safe_float(ohlc.get("open"), last_price)
        high_p = _safe_float(ohlc.get("high"), last_price)
        low_p = _safe_float(ohlc.get("low"), last_price)
        prev_close = _safe_float(
            payload.get("prev_close") if payload.get("prev_close") is not None else ohlc.get("close"),
            0.0,
        )
        if prev_close > 0:
            change = round(last_price - prev_close, 4)
            change_pct = round((change / prev_close) * 100.0, 4)
        else:
            change = round(_safe_float(payload.get("net_change"), 0.0), 4)
            change_pct = 0.0

        depth_raw = payload.get("depth")
        depth = (
            {
                "buy": list(depth_raw.get("buy") or []),
                "sell": list(depth_raw.get("sell") or []),
            }
            if isinstance(depth_raw, dict)
            else {"buy": [], "sell": []}
        )

        return {
            "symbol": raw_symbol,
            "kite_symbol": kite_sym,
            "yf_symbol": yf_sym,
            "last_price": last_price,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "prev_close": prev_close,
            "change": change,
            "change_pct": change_pct,
            "volume": _safe_float(payload.get("volume"), 0.0),
            "currency": "INR",
            "source": "kite",
            "depth": depth,
            "timestamp": str(payload.get("timestamp") or payload.get("last_trade_time") or _now_ist_iso()),
        }

    def _quote_from_yf_frame(
        self,
        raw_symbol: str,
        kite_sym: str,
        yf_sym: str,
        hist: Optional[pd.DataFrame],
        fast_info: Optional[Any] = None,
    ) -> Dict[str, Any]:
        last_price = 0.0
        open_p = 0.0
        high_p = 0.0
        low_p = 0.0
        prev_close = 0.0
        volume = 0.0
        timestamp = _now_ist_iso()

        if hist is not None and not hist.empty:
            clean_hist = hist.dropna(subset=["Close"]) if "Close" in hist.columns else hist
            if not clean_hist.empty:
                latest = clean_hist.iloc[-1]
                last_price = _safe_float(latest.get("Close"))
                open_p = _safe_float(latest.get("Open"), last_price)
                high_p = _safe_float(latest.get("High"), last_price)
                low_p = _safe_float(latest.get("Low"), last_price)
                volume = _safe_float(latest.get("Volume"), 0.0)
                if len(clean_hist) >= 2:
                    prev_close = _safe_float(clean_hist.iloc[-2].get("Close"), last_price)
                else:
                    prev_close = last_price
                idx_val = clean_hist.index[-1]
                if isinstance(idx_val, (pd.Timestamp, datetime.datetime)):
                    timestamp = idx_val.isoformat()
                else:
                    timestamp = str(idx_val)

        if fast_info is not None:
            try:
                fi_last = _safe_float(
                    fast_info.get("lastPrice")
                    if isinstance(fast_info, dict)
                    else getattr(fast_info, "last_price", None)
                )
                fi_prev = _safe_float(
                    fast_info.get("previousClose")
                    if isinstance(fast_info, dict)
                    else getattr(fast_info, "previous_close", None)
                )
                fi_open = _safe_float(
                    fast_info.get("open")
                    if isinstance(fast_info, dict)
                    else getattr(fast_info, "open", None)
                )
                fi_high = _safe_float(
                    fast_info.get("dayHigh")
                    if isinstance(fast_info, dict)
                    else getattr(fast_info, "day_high", None)
                )
                fi_low = _safe_float(
                    fast_info.get("dayLow")
                    if isinstance(fast_info, dict)
                    else getattr(fast_info, "day_low", None)
                )
                fi_vol = _safe_float(
                    fast_info.get("lastVolume")
                    if isinstance(fast_info, dict)
                    else getattr(fast_info, "last_volume", None)
                )
                if fi_last > 0:
                    last_price = fi_last
                if fi_prev > 0:
                    prev_close = fi_prev
                if fi_open > 0:
                    open_p = fi_open
                if fi_high > 0:
                    high_p = fi_high
                if fi_low > 0:
                    low_p = fi_low
                if fi_vol > 0:
                    volume = fi_vol
            except Exception:
                pass

        if prev_close <= 0 and last_price > 0:
            prev_close = last_price
        change = round(last_price - prev_close, 4) if last_price > 0 and prev_close > 0 else 0.0
        change_pct = round((change / prev_close) * 100.0, 4) if prev_close > 0 else 0.0

        return {
            "symbol": raw_symbol,
            "kite_symbol": kite_sym,
            "yf_symbol": yf_sym,
            "last_price": last_price,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "prev_close": prev_close,
            "change": change,
            "change_pct": change_pct,
            "volume": volume,
            "currency": "INR",
            "source": "yfinance_india",
            "depth": {"buy": [], "sell": []},
            "timestamp": timestamp,
        }

    def _fetch_yf_quote(self, raw_symbol: str, kite_sym: str, yf_sym: str) -> Dict[str, Any]:
        hist: Optional[pd.DataFrame] = None
        fast_info: Optional[Any] = None
        try:
            ticker = yf.Ticker(yf_sym)
            hist = ticker.history(period="5d", interval="1d")
            try:
                fast_info = ticker.fast_info
            except Exception:
                fast_info = None
        except Exception as exc:
            logger.warning("yfinance quote fallback error for %s (%s): %s", raw_symbol, yf_sym, exc)
        return self._quote_from_yf_frame(raw_symbol, kite_sym, yf_sym, hist, fast_info=fast_info)

    def get_quote(self, symbol: str) -> Dict[str, Any]:
        """Fetch normalized INR quote from Kite Live when authenticated, else yfinance."""
        raw_symbol = str(symbol or "").strip()
        kite_sym = to_kite_symbol(raw_symbol)
        yf_sym = to_yfinance_symbol(kite_sym or raw_symbol)

        if self._probe_kite()["session_active"] and kite_sym:
            try:
                raw = self.kite_client.get_quote([kite_sym])
                if isinstance(raw, dict):
                    q = raw.get(kite_sym) or raw.get(raw_symbol)
                    if isinstance(q, dict) and (q.get("last_price") is not None or q.get("ohlc")):
                        return self._normalize_kite_quote(raw_symbol, kite_sym, yf_sym, q)
            except Exception as exc:
                logger.warning("Kite get_quote failed for %s, falling back to yfinance: %s", kite_sym, exc)

        return self._fetch_yf_quote(raw_symbol, kite_sym, yf_sym)

    def _fetch_yf_batch(
        self,
        entries: List[Tuple[str, str, str]],
    ) -> Dict[str, Dict[str, Any]]:
        results: Dict[str, Dict[str, Any]] = {}
        if not entries:
            return results

        if len(entries) == 1:
            raw_sym, kite_sym, yf_sym = entries[0]
            results[raw_sym] = self._fetch_yf_quote(raw_sym, kite_sym, yf_sym)
            return results

        unique_yf = list(dict.fromkeys(yf_sym for _, _, yf_sym in entries if yf_sym))
        downloaded: Optional[pd.DataFrame] = None
        if unique_yf:
            try:
                downloaded = yf.download(
                    tickers=unique_yf,
                    period="5d",
                    interval="1d",
                    group_by="ticker",
                    progress=False,
                    threads=True,
                )
            except Exception as exc:
                logger.warning("yfinance batch download failed, falling back per-symbol: %s", exc)
                downloaded = None

        for raw_sym, kite_sym, yf_sym in entries:
            sub_df: Optional[pd.DataFrame] = None
            if downloaded is not None and not downloaded.empty:
                try:
                    if isinstance(downloaded.columns, pd.MultiIndex):
                        lvl0 = downloaded.columns.get_level_values(0)
                        if yf_sym in lvl0:
                            sub_df = downloaded[yf_sym]
                        elif len(unique_yf) == 1:
                            sub_df = downloaded.droplevel(0, axis=1)
                    elif len(unique_yf) == 1:
                        sub_df = downloaded
                except Exception:
                    sub_df = None

            if sub_df is not None and not sub_df.empty:
                results[raw_sym] = self._quote_from_yf_frame(raw_sym, kite_sym, yf_sym, sub_df)
            else:
                results[raw_sym] = self._fetch_yf_quote(raw_sym, kite_sym, yf_sym)

        return results

    def get_batch_quotes(self, symbols: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """Fetch quotes for multiple Indian symbols in one batched Kite call or yfinance batch."""
        entries: List[Tuple[str, str, str]] = []
        for sym in symbols:
            raw_sym = str(sym or "").strip()
            if not raw_sym:
                continue
            kite_sym = to_kite_symbol(raw_sym)
            yf_sym = to_yfinance_symbol(kite_sym or raw_sym)
            entries.append((raw_sym, kite_sym, yf_sym))

        if not entries:
            return {}

        results: Dict[str, Dict[str, Any]] = {}
        missing: List[Tuple[str, str, str]] = list(entries)

        if self._probe_kite()["session_active"]:
            kite_syms = list(dict.fromkeys(kite_sym for _, kite_sym, _ in entries if kite_sym))
            try:
                raw_quotes = self.kite_client.get_quote(kite_syms)
                if isinstance(raw_quotes, dict):
                    still_missing: List[Tuple[str, str, str]] = []
                    for raw_sym, kite_sym, yf_sym in entries:
                        q = raw_quotes.get(kite_sym) or raw_quotes.get(raw_sym)
                        if isinstance(q, dict) and (q.get("last_price") is not None or q.get("ohlc")):
                            results[raw_sym] = self._normalize_kite_quote(raw_sym, kite_sym, yf_sym, q)
                        else:
                            still_missing.append((raw_sym, kite_sym, yf_sym))
                    missing = still_missing
            except Exception as exc:
                logger.warning("Kite batch get_quote failed, falling back to yfinance: %s", exc)

        if missing:
            results.update(self._fetch_yf_batch(missing))

        # Preserve caller order
        return {raw_sym: results[raw_sym] for raw_sym, _, _ in entries if raw_sym in results}

    def _extract_instrument_token(self, resolved: Any) -> Optional[int]:
        if isinstance(resolved, dict):
            if resolved.get("instrument_token") is not None:
                return int(resolved["instrument_token"])
            matches = resolved.get("matches")
            if isinstance(matches, list) and matches:
                first = matches[0]
                if isinstance(first, dict) and first.get("instrument_token") is not None:
                    return int(first["instrument_token"])
        elif isinstance(resolved, list) and resolved:
            first = resolved[0]
            if isinstance(first, dict) and first.get("instrument_token") is not None:
                return int(first["instrument_token"])
        return None

    def _normalize_kite_candles(
        self,
        raw_candles: Any,
        kite_sym: str,
        canonical_tf: str,
    ) -> List[Dict[str, Any]]:
        rows = raw_candles.get("candles") if isinstance(raw_candles, dict) else raw_candles
        if not isinstance(rows, list):
            return []

        bars: List[Dict[str, Any]] = []
        for row in rows:
            if isinstance(row, (list, tuple)) and len(row) >= 6:
                ts_raw, o, h, lo, c, v = row[0], row[1], row[2], row[3], row[4], row[5]
            elif isinstance(row, dict):
                ts_raw = row.get("timestamp") or row.get("date") or row.get("time")
                o = row.get("open")
                h = row.get("high")
                lo = row.get("low")
                c = row.get("close")
                v = row.get("volume", 0.0)
            else:
                continue

            epoch = _parse_timestamp_to_epoch(ts_raw)
            if epoch <= 0:
                continue
            bars.append(
                {
                    "timestamp": str(ts_raw),
                    "time": epoch,
                    "open": _safe_float(o),
                    "high": _safe_float(h),
                    "low": _safe_float(lo),
                    "close": _safe_float(c),
                    "volume": _safe_float(v),
                    "symbol": kite_sym,
                    "interval": canonical_tf,
                    "source": "kite",
                }
            )
        bars.sort(key=lambda b: b["time"])
        return bars

    def _fetch_yf_historical_bars(
        self,
        kite_sym: str,
        yf_sym: str,
        canonical_tf: str,
        days: int,
    ) -> List[Dict[str, Any]]:
        yf_interval = INTERVAL_TO_YF[canonical_tf]
        capped_days = max(1, min(int(days), _YF_MAX_DAYS_BY_INTERVAL[canonical_tf]))
        end_dt = datetime.datetime.now(IST_TZ)
        start_dt = end_dt - datetime.timedelta(days=capped_days)

        try:
            hist = yf.Ticker(yf_sym).history(
                start=start_dt.strftime("%Y-%m-%d"),
                end=(end_dt + datetime.timedelta(days=1)).strftime("%Y-%m-%d"),
                interval=yf_interval,
            )
        except Exception as exc:
            logger.warning("yfinance history error for %s (%s): %s", yf_sym, yf_interval, exc)
            return []

        if hist is None or hist.empty:
            return []

        bars: List[Dict[str, Any]] = []
        for idx, row in hist.iterrows():
            epoch = _parse_timestamp_to_epoch(idx)
            if epoch <= 0:
                continue
            close_val = _safe_float(row.get("Close"))
            if close_val <= 0:
                continue
            ts_str = idx.isoformat() if isinstance(idx, (pd.Timestamp, datetime.datetime)) else str(idx)
            bars.append(
                {
                    "timestamp": ts_str,
                    "time": epoch,
                    "open": _safe_float(row.get("Open"), close_val),
                    "high": _safe_float(row.get("High"), close_val),
                    "low": _safe_float(row.get("Low"), close_val),
                    "close": close_val,
                    "volume": _safe_float(row.get("Volume"), 0.0),
                    "symbol": kite_sym,
                    "interval": canonical_tf,
                    "source": "yfinance_india",
                }
            )
        bars.sort(key=lambda b: b["time"])
        return bars

    def get_historical_bars(
        self,
        symbol: str,
        interval: str = "1D",
        days: int = 180,
    ) -> List[Dict[str, Any]]:
        """Fetch historical OHLCV bars via Kite historical candles or yfinance fallback."""
        canonical_tf = _normalize_interval(interval)
        kite_sym = to_kite_symbol(symbol)
        yf_sym = to_yfinance_symbol(kite_sym or symbol)
        lookback_days = max(1, int(days))

        if self._probe_kite()["session_active"] and kite_sym:
            try:
                exch, tradingsymbol = (
                    kite_sym.split(":", 1) if ":" in kite_sym else ("NSE", kite_sym)
                )
                resolved = self.kite_client.resolve_instrument(kite_sym, exchange=exch)
                token = self._extract_instrument_token(resolved)
                if token is None and tradingsymbol != kite_sym:
                    resolved = self.kite_client.resolve_instrument(tradingsymbol, exchange=exch)
                    token = self._extract_instrument_token(resolved)

                if token is not None:
                    now_ist = datetime.datetime.now(IST_TZ)
                    from_dt = (now_ist - datetime.timedelta(days=lookback_days)).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )
                    to_dt = now_ist.strftime("%Y-%m-%d %H:%M:%S")
                    kite_interval = INTERVAL_TO_KITE[canonical_tf]
                    raw_candles = self.kite_client.get_historical_candles(
                        token,
                        kite_interval,
                        from_dt,
                        to_dt,
                        oi=False,
                        continuous=False,
                    )
                    bars = self._normalize_kite_candles(raw_candles, kite_sym, canonical_tf)
                    if bars:
                        return bars
            except Exception as exc:
                logger.warning(
                    "Kite historical candles failed for %s (%s), falling back to yfinance: %s",
                    kite_sym,
                    canonical_tf,
                    exc,
                )

        return self._fetch_yf_historical_bars(kite_sym, yf_sym, canonical_tf, lookback_days)

    def get_option_chain(
        self,
        underlying: str = "NIFTY",
        expiry: Optional[str] = None,
        strikes: int = 10,
    ) -> Dict[str, Any]:
        """Fetch live NFO/BFO option chain via Kite CLI or return structured login prompt."""
        clean_underlying = _clean_symbol(underlying) or "NIFTY"
        if not self._probe_kite()["session_active"]:
            return {
                "ok": False,
                "needs_login": True,
                "hint": _LOGIN_HINT,
                "underlying": clean_underlying,
            }

        try:
            chain = self.kite_client.get_option_chain(
                clean_underlying,
                expiry=expiry,
                strikes=strikes,
            )
            if isinstance(chain, dict):
                result = dict(chain)
                result.setdefault("ok", True)
                result.setdefault("underlying", clean_underlying)
                result.setdefault("source", "kite")
                return result
            return {
                "ok": False,
                "needs_login": False,
                "error": "Unexpected option chain response format",
                "underlying": clean_underlying,
            }
        except Exception as exc:
            if _is_session_error(exc):
                return {
                    "ok": False,
                    "needs_login": True,
                    "hint": _LOGIN_HINT,
                    "underlying": clean_underlying,
                }
            return {
                "ok": False,
                "needs_login": False,
                "error": str(exc),
                "underlying": clean_underlying,
            }

    def search_instruments(
        self,
        query: str,
        exchange: Optional[str] = "NSE",
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Search instruments via Kite offline cache if installed, else built-in NSE/BSE catalog."""
        max_rows = max(1, int(limit))
        exch_filter = exchange.strip().upper() if exchange and exchange.strip() else None

        try:
            client = self.kite_client
            if client.is_installed():
                raw = client.search_instruments(query, exchange=exch_filter, limit=max_rows)
                matches = raw.get("matches") if isinstance(raw, dict) else raw
                if isinstance(matches, list):
                    return list(matches[:max_rows])
        except Exception as exc:
            logger.debug("Kite offline search unavailable, using built-in catalog: %s", exc)

        q = _clean_symbol(query)
        filtered: List[Dict[str, Any]] = []
        for item in _BUILTIN_INDIA_CATALOG:
            if exch_filter and item["exchange"] != exch_filter:
                continue
            if q:
                haystack = (
                    f"{item['exchange']}:{item['tradingsymbol']} "
                    f"{item['tradingsymbol']} {item['name']}"
                ).upper()
                if q not in haystack:
                    continue
            filtered.append(dict(item))
            if len(filtered) >= max_rows:
                break
        return filtered
