"""
tools/kite_client.py
Safe Python bridge for the official Zerodha Kite CLI (`kite`).

Design & Safety Guarantees:
1. Auto-discovers `kite` binary on PATH, via `KITE_CLI_PATH`, or in
   `%LOCALAPPDATA%\\Programs\\kite\\kite.exe` (Windows default install location).
2. Read-only market data & portfolio inspection via `kite --json ...`.
3. Never invokes `kite auth login`, never opens the interactive TUI, and never
   reads or logs `config.json` or access tokens.
4. Paper-by-default order safety: `preview_order()` strictly runs dry-run requests
   without `--confirm` so paper trading never places real-money orders.
"""

from __future__ import annotations

import datetime
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

logger = logging.getLogger(__name__)
IST_TZ = ZoneInfo("Asia/Kolkata")

_VALID_EXCHANGES = frozenset({"NSE", "BSE", "NFO", "BFO", "MCX", "CDS", "BCD", "NCO"})
_VALID_VARIETIES = frozenset({"regular", "amo", "co", "iceberg", "auction"})
_VALID_VALIDITIES = frozenset({"DAY", "IOC", "TTL"})
_VALID_PRODUCTS = frozenset({"CNC", "NRML", "MIS", "MTF", "BO", "CO"})
_VALID_ORDER_TYPES = frozenset({"MARKET", "LIMIT", "SL", "SL-M"})
_VALID_SEGMENTS = frozenset({"equity", "commodity"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_ORDER_TRADINGSYMBOL_RE = re.compile(r"^[A-Z0-9&._-]{1,40}$")
_INSTRUMENT_SYMBOL_RE = re.compile(r"^[A-Z0-9 .&_/-]{1,40}$")
_UNDERLYING_RE = re.compile(r"^[A-Z0-9&._-]{1,32}$")
_EXPIRY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LAUNCH_SYM_RE = re.compile(r"^[A-Z0-9 .:&_-]{1,40}$")


def _safe_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _require_positive_float(name: str, value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite positive number, not bool.")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite positive number.") from exc
    if not math.isfinite(num) or num <= 0:
        raise ValueError(f"{name} must be a finite positive number.")
    return num


def _require_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer, not bool.")
    try:
        fval = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive integer.") from exc
    if not math.isfinite(fval) or fval <= 0 or not fval.is_integer():
        raise ValueError(f"{name} must be a positive integer.")
    return int(fval)


def _clamp_int(name: str, value: Any, lo: int, hi: int, default: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer, not bool.")
    if value is None:
        return default
    try:
        fval = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer.") from exc
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be a finite integer.")
    return max(lo, min(hi, int(fval)))


def _validate_exchange(exchange: str) -> str:
    clean = str(exchange or "").strip().upper()
    if clean not in _VALID_EXCHANGES:
        raise ValueError(f"Unsupported exchange: {exchange!r}")
    return clean


def _validate_kite_instrument(ks: str, *, allow_space: bool = True) -> Tuple[str, str]:
    clean = str(ks or "").strip().upper()
    if not clean or _CONTROL_CHARS_RE.search(clean) or clean.startswith("-"):
        raise ValueError(f"Invalid Kite instrument: {ks!r}")
    if ":" in clean:
        exch, ts = clean.split(":", 1)
    else:
        exch, ts = "NSE", clean
    clean_exch = _validate_exchange(exch)
    clean_ts = ts.strip().upper()
    pattern = _INSTRUMENT_SYMBOL_RE if allow_space else _ORDER_TRADINGSYMBOL_RE
    if not clean_ts or clean_ts.startswith("-") or not pattern.fullmatch(clean_ts):
        raise ValueError(f"Invalid Kite tradingsymbol: {ts!r}")
    return clean_exch, clean_ts

_INDEX_YF_TO_KITE: Dict[str, str] = {
    "^NSEI": "NSE:NIFTY 50",
    "NIFTY": "NSE:NIFTY 50",
    "NIFTY50": "NSE:NIFTY 50",
    "NIFTY 50": "NSE:NIFTY 50",
    "^NSEBANK": "NSE:NIFTY BANK",
    "BANKNIFTY": "NSE:NIFTY BANK",
    "NIFTY BANK": "NSE:NIFTY BANK",
    "^CNXIT": "NSE:NIFTY IT",
    "^INDIAVIX": "NSE:INDIA VIX",
    "^BSESN": "BSE:SENSEX",
    "SENSEX": "BSE:SENSEX",
}
_INDEX_KITE_TO_YF: Dict[str, str] = {
    "NSE:NIFTY 50": "^NSEI",
    "NSE:NIFTY BANK": "^NSEBANK",
    "NSE:NIFTY IT": "^CNXIT",
    "NSE:INDIA VIX": "^INDIAVIX",
    "BSE:SENSEX": "^BSESN",
}

_INTERVAL_TO_KITE: Dict[str, str] = {
    "1m": "minute",
    "minute": "minute",
    "3m": "3minute",
    "3minute": "3minute",
    "5m": "5minute",
    "5minute": "5minute",
    "10m": "10minute",
    "10minute": "10minute",
    "15m": "15minute",
    "15minute": "15minute",
    "30m": "30minute",
    "30minute": "30minute",
    "60m": "60minute",
    "1h": "60minute",
    "60minute": "60minute",
    "1d": "day",
    "day": "day",
}


def resolve_kite_binary(explicit_path: Optional[str] = None) -> Optional[str]:
    """Locate the installed `kite` CLI executable via the canonical `KiteCLIClient` resolver."""
    from tools.kite_cli_client import KiteCLIClient

    found = KiteCLIClient(binary_path=explicit_path).find_binary()
    return os.path.abspath(found) if found else None


def is_indian_symbol(symbol: str) -> bool:
    """Return True if `symbol` targets NSE/BSE Indian markets."""
    sym = str(symbol or "").strip().upper()
    if not sym:
        return False
    if sym.endswith((".NS", ".BO")):
        return True
    if sym.startswith(("NSE:", "BSE:", "NFO:", "BFO:", "MCX:")):
        return True
    return sym in _INDEX_YF_TO_KITE


def to_kite_instrument(symbol: str, default_exchange: str = "NSE") -> str:
    """Convert Meridian/Yahoo ticker (e.g. `RELIANCE.NS`, `TCS.BO`, `^NSEI`) to Kite `EXCHANGE:TRADINGSYMBOL`."""
    raw = str(symbol or "").strip().upper()
    if not raw:
        return ""
    if raw in _INDEX_YF_TO_KITE:
        return _INDEX_YF_TO_KITE[raw]
    if ":" in raw:
        exch, ts = raw.split(":", 1)
        return f"{exch.strip()}:{ts.strip()}"
    if raw.endswith(".NS"):
        return f"NSE:{raw[:-3]}"
    if raw.endswith(".BO"):
        return f"BSE:{raw[:-3]}"
    return f"{default_exchange.strip().upper()}:{raw}"


def to_yahoo_indian_symbol(symbol: str) -> str:
    """Convert Kite `EXCHANGE:TRADINGSYMBOL` (e.g. `NSE:INFY`, `BSE:TCS`) to Yahoo `.NS`/`.BO` notation."""
    raw = str(symbol or "").strip().upper()
    if not raw:
        return ""
    if raw in _INDEX_KITE_TO_YF:
        return _INDEX_KITE_TO_YF[raw]
    if raw.endswith((".NS", ".BO")) or raw.startswith("^"):
        return raw
    if ":" in raw:
        exch, ts = raw.split(":", 1)
        exch = exch.strip()
        ts = ts.strip()
        if exch == "NSE":
            return f"{ts}.NS"
        if exch == "BSE":
            return f"{ts}.BO"
        return ts
    return f"{raw}.NS"


class KiteClient:
    """Subprocess JSON wrapper around the official Zerodha `kite` CLI."""

    def __init__(
        self,
        binary_path: Optional[str] = None,
        timeout_seconds: float = 10.0,
        session_ttl_seconds: float = 15.0,
    ) -> None:
        self.binary_path = resolve_kite_binary(binary_path)
        self.timeout_seconds = max(2.0, float(timeout_seconds))
        self.session_ttl_seconds = max(1.0, float(session_ttl_seconds))
        self._lock = threading.Lock()
        self._doctor_cache: Optional[Tuple[float, Dict[str, Any]]] = None
        self._token_cache: Dict[str, int] = {}

    @property
    def is_installed(self) -> bool:
        return bool(self.binary_path and os.path.isfile(self.binary_path))

    def _run_json(
        self,
        args: Sequence[str],
        *,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Run `kite --json <args>` safely without shell interpolation."""
        if not self.is_installed:
            return {
                "ok": False,
                "error": {
                    "type": "BinaryNotFound",
                    "message": "Kite CLI (`kite`) executable not found on PATH or LocalAppData.",
                },
            }

        # Delegate shared CLI safety gates to canonical KiteCLIClient (plus block all `auth` subcommands)
        from tools.kite_cli_client import KiteCLIClient, KiteCLIError

        clean_args = [str(a) for a in args if str(a).strip()]
        if not clean_args:
            return {"ok": False, "error": {"type": "UsageError", "message": "Empty kite command."}}
        lower_tokens = [a.strip().lower() for a in clean_args]
        non_flag_tokens = [t for t in lower_tokens if not t.startswith("-")]
        if non_flag_tokens and non_flag_tokens[0] == "auth":
            return {
                "ok": False,
                "error": {
                    "type": "SafetyBlocked",
                    "message": "Interactive `kite auth` commands must be run by the user in their own terminal.",
                },
            }
        try:
            KiteCLIClient._validate_args_safe(clean_args, is_confirmed_write=False)
        except KiteCLIError as exc:
            return {
                "ok": False,
                "error": {
                    "type": "SafetyBlocked",
                    "message": exc.message,
                },
            }
        cmd = [self.binary_path, "--json", *clean_args]  # type: ignore[list-item]

        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=float(timeout or self.timeout_seconds),
                shell=False,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "error": {"type": "Timeout", "message": f"Kite CLI timed out after {timeout or self.timeout_seconds:.1f}s."},
            }
        except Exception as exc:
            return {"ok": False, "error": {"type": "SubprocessError", "message": str(exc)}}

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if not stdout:
            return {
                "ok": False,
                "error": {
                    "type": "EmptyOutput",
                    "message": stderr or f"Kite CLI exited with code {proc.returncode}.",
                },
            }

        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError:
            return {
                "ok": False,
                "error": {"type": "InvalidJSON", "message": stdout[:300] or stderr[:300]},
            }

        if isinstance(parsed, dict) and parsed.get("ok") is False:
            return parsed
        if proc.returncode != 0 and isinstance(parsed, dict) and "error" in parsed:
            return {"ok": False, "error": parsed["error"]}
        return {"ok": True, "data": parsed}

    def get_doctor(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Run `kite --json doctor` (cached briefly) and return normalized health/auth state."""
        now = time.monotonic()
        with self._lock:
            if not force_refresh and self._doctor_cache is not None:
                ts, cached = self._doctor_cache
                if (now - ts) < self.session_ttl_seconds:
                    return dict(cached)

        if not self.is_installed:
            res = {
                "installed": False,
                "ok": False,
                "authenticated": False,
                "needs_login": True,
                "version": None,
                "reason": "Kite CLI not installed",
                "binary_path": None,
            }
            with self._lock:
                self._doctor_cache = (now, res)
            return res

        raw = self._run_json(["doctor", "--no-live"] if not force_refresh else ["doctor"], timeout=8.0)
        # Note: `kite --json doctor` prints the full doctor JSON object directly even when ok=false
        doc = raw.get("data") if raw.get("ok") else raw
        if not isinstance(doc, dict):
            doc = {}

        ok_flag = bool(doc.get("ok"))
        auth_obj = doc.get("auth") or {}
        token_present = bool((auth_obj.get("access_token") or {}).get("present"))
        api_reason = str((doc.get("api") or {}).get("reason") or "")
        err_msg = str((doc.get("error") or {}).get("message") or api_reason or "")
        if not ok_flag and not err_msg and not token_present:
            err_msg = "not logged in; run `kite auth login`"

        res = {
            "installed": True,
            "ok": ok_flag,
            "authenticated": ok_flag or token_present,
            "needs_login": not (ok_flag or token_present),
            "version": doc.get("version"),
            "api_root": doc.get("api_root"),
            "reason": err_msg or ("Session active" if ok_flag else "Unavailable"),
            "binary_path": self.binary_path,
            "setup": doc.get("setup") or [],
        }
        with self._lock:
            self._doctor_cache = (now, res)
        return res

    def is_authenticated(self) -> bool:
        """Return True when Kite CLI is installed and has an active session."""
        doc = self.get_doctor(force_refresh=False)
        return bool(doc.get("authenticated"))

    def get_ltp(self, symbols: Sequence[str]) -> Dict[str, float]:
        """Fetch Last Traded Price for symbols (accepts `.NS`, `.BO`, or `NSE:` formats), keyed by original symbol."""
        raw_syms = [str(s).strip() for s in symbols if str(s).strip()]
        if not raw_syms:
            return {}
        kite_to_orig: Dict[str, List[str]] = {}
        for s in raw_syms:
            ks = to_kite_instrument(s)
            if ks:
                kite_to_orig.setdefault(ks, []).append(s.upper())

        resp = self._run_json(["market", "ltp", *sorted(kite_to_orig.keys())])
        if not resp.get("ok"):
            return {}
        payload = resp.get("data") or {}
        if not isinstance(payload, dict):
            return {}

        out: Dict[str, float] = {}
        for ks, orig_list in kite_to_orig.items():
            entry = payload.get(ks)
            if isinstance(entry, dict):
                px = _safe_float(entry.get("last_price"), 0.0)
                if px > 0:
                    for orig in orig_list:
                        out[orig] = px
        return out

    def get_quotes(self, symbols: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """Fetch full Kite market quotes (LTP, OHLC, volume, depth) keyed by normalized uppercase input symbol."""
        raw_syms = [str(s).strip() for s in symbols if str(s).strip()]
        if not raw_syms:
            return {}
        kite_to_orig: Dict[str, List[str]] = {}
        for s in raw_syms:
            ks = to_kite_instrument(s)
            if ks:
                kite_to_orig.setdefault(ks, []).append(s.upper())

        resp = self._run_json(["market", "quote", *sorted(kite_to_orig.keys())])
        if not resp.get("ok"):
            return {}
        payload = resp.get("data") or {}
        if not isinstance(payload, dict):
            return {}

        out: Dict[str, Dict[str, Any]] = {}
        for ks, orig_list in kite_to_orig.items():
            entry = payload.get(ks)
            if not isinstance(entry, dict):
                continue
            ohlc = entry.get("ohlc") or {}
            depth = entry.get("depth") or {}
            buy_depth = depth.get("buy") or []
            sell_depth = depth.get("sell") or []
            best_bid = _safe_float(buy_depth[0].get("price"), 0.0) if buy_depth and isinstance(buy_depth[0], dict) else None
            best_ask = _safe_float(sell_depth[0].get("price"), 0.0) if sell_depth and isinstance(sell_depth[0], dict) else None
            norm_q = {
                "symbol": ks,
                "last_price": _safe_float(entry.get("last_price"), 0.0),
                "volume": _safe_float(entry.get("volume"), 0.0),
                "open": _safe_float(ohlc.get("open"), 0.0),
                "high": _safe_float(ohlc.get("high"), 0.0),
                "low": _safe_float(ohlc.get("low"), 0.0),
                "close": _safe_float(ohlc.get("close"), 0.0),
                "bid": best_bid,
                "ask": best_ask,
                "timestamp": entry.get("timestamp") or entry.get("last_trade_time"),
                "oi": _safe_float(entry.get("oi"), 0.0),
                "raw": entry,
            }
            for orig in orig_list:
                out[orig] = norm_q
        return out

    def search_instruments(self, query: str, exchange: str = "NSE", limit: int = 10) -> List[Dict[str, Any]]:
        """Search Kite instruments via `kite --json market search`."""
        q = str(query or "").strip()
        if not q:
            return []
        if q.startswith("-") or _CONTROL_CHARS_RE.search(q):
            raise ValueError(f"Invalid instrument search query: {query!r}")
        safe_limit = _clamp_int("limit", limit, 1, 50, 10)
        args = ["market", "search", q, "--limit", str(safe_limit)]
        if exchange:
            args.extend(["--exchange", _validate_exchange(exchange)])
        resp = self._run_json(args)
        if not resp.get("ok"):
            return []
        data = resp.get("data")
        if isinstance(data, dict):
            return list(data.get("matches") or data.get("instruments") or [])
        if isinstance(data, list):
            return list(data)
        return []

    def resolve_instrument(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Resolve an instrument's token and metadata via `kite --json market resolve`."""
        ks = to_kite_instrument(symbol)
        if not ks:
            return None
        resp = self._run_json(["market", "resolve", ks])
        if not resp.get("ok"):
            return None
        data = resp.get("data") or {}
        if isinstance(data, dict):
            matches = data.get("matches")
            if isinstance(matches, list) and matches:
                tok = matches[0].get("instrument_token")
                if tok:
                    self._token_cache[ks] = int(tok)
                return dict(matches[0])
            if data.get("instrument_token"):
                self._token_cache[ks] = int(data["instrument_token"])
                return dict(data)
        return None

    def get_historical_candles(
        self,
        symbol: str,
        *,
        interval: str = "15m",
        lookback_days: int = 5,
        from_dt: Optional[datetime.datetime] = None,
        to_dt: Optional[datetime.datetime] = None,
    ) -> pd.DataFrame:
        """Fetch historical OHLCV candles from Kite CLI and return canonical DataFrame."""
        ks = to_kite_instrument(symbol)
        if not ks:
            return pd.DataFrame()
        kite_interval = _INTERVAL_TO_KITE.get(interval.strip().lower())
        if not kite_interval:
            return pd.DataFrame()

        tok = self._token_cache.get(ks)
        if tok is None:
            meta = self.resolve_instrument(ks)
            if meta and meta.get("instrument_token"):
                tok = int(meta["instrument_token"])
        if tok is None:
            return pd.DataFrame()

        end_ist = (to_dt or datetime.datetime.now(IST_TZ)).astimezone(IST_TZ)
        start_ist = (from_dt or (end_ist - datetime.timedelta(days=max(1, int(lookback_days))))).astimezone(IST_TZ)
        resp = self._run_json([
            "historical",
            "candles",
            "--instrument-token",
            str(tok),
            "--interval",
            kite_interval,
            "--from",
            start_ist.strftime("%Y-%m-%d %H:%M:%S"),
            "--to",
            end_ist.strftime("%Y-%m-%d %H:%M:%S"),
        ])
        if not resp.get("ok"):
            return pd.DataFrame()

        raw = resp.get("data")
        candles = raw.get("candles") if isinstance(raw, dict) else raw
        if not isinstance(candles, list) or not candles:
            return pd.DataFrame()

        rows: List[Dict[str, Any]] = []
        for c in candles:
            if isinstance(c, dict):
                ts = c.get("date") or c.get("timestamp")
                rows.append({
                    "Date": ts,
                    "Open": float(c.get("open") or 0.0),
                    "High": float(c.get("high") or 0.0),
                    "Low": float(c.get("low") or 0.0),
                    "Close": float(c.get("close") or 0.0),
                    "Volume": float(c.get("volume") or 0.0),
                })
            elif isinstance(c, (list, tuple)) and len(c) >= 6:
                rows.append({
                    "Date": c[0],
                    "Open": float(c[1] or 0.0),
                    "High": float(c[2] or 0.0),
                    "Low": float(c[3] or 0.0),
                    "Close": float(c[4] or 0.0),
                    "Volume": float(c[5] or 0.0),
                })
        if not rows:
            return pd.DataFrame()

        df = pd.DataFrame(rows)
        df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
        df = df.dropna(subset=["Date", "Close"]).set_index("Date").sort_index()
        return df

    def get_option_chain(self, underlying: str = "NIFTY", expiry: Optional[str] = None, strikes: int = 5) -> Dict[str, Any]:
        """Fetch live Indian F&O option chain snapshot (`NIFTY`, `BANKNIFTY`, etc.)."""
        clean_underlying = str(underlying or "").strip().upper()
        if (
            not clean_underlying
            or clean_underlying.startswith("-")
            or _CONTROL_CHARS_RE.search(clean_underlying)
            or not _UNDERLYING_RE.fullmatch(clean_underlying)
        ):
            raise ValueError(f"Invalid option chain underlying: {underlying!r}")
        safe_strikes = _clamp_int("strikes", strikes, 1, 25, 5)
        args = ["options", "chain", clean_underlying, "--strikes", str(safe_strikes)]
        if expiry:
            clean_expiry = str(expiry).strip()
            if not _EXPIRY_RE.fullmatch(clean_expiry):
                raise ValueError(f"Invalid expiry date (expected YYYY-MM-DD): {expiry!r}")
            args.extend(["--expiry", clean_expiry])
        resp = self._run_json(args, timeout=12.0)
        if not resp.get("ok"):
            return {"ok": False, "error": resp.get("error")}
        data = resp.get("data")
        return {"ok": True, "data": data}

    def get_holdings(self) -> Tuple[bool, List[Dict[str, Any]], str]:
        resp = self._run_json(["portfolio", "holdings"])
        if not resp.get("ok"):
            return False, [], str((resp.get("error") or {}).get("message") or "Unable to fetch Kite holdings.")
        data = resp.get("data")
        return True, (list(data) if isinstance(data, list) else []), "OK"

    def get_positions(self) -> Tuple[bool, Dict[str, Any], str]:
        resp = self._run_json(["portfolio", "positions"])
        if not resp.get("ok"):
            return False, {"net": [], "day": []}, str((resp.get("error") or {}).get("message") or "Unable to fetch Kite positions.")
        data = resp.get("data")
        return True, (dict(data) if isinstance(data, dict) else {"net": [], "day": []}), "OK"

    def get_portfolio_summary(self) -> Tuple[bool, Dict[str, Any], str]:
        resp = self._run_json(["portfolio", "summary"])
        if not resp.get("ok"):
            return False, {}, str((resp.get("error") or {}).get("message") or "Unable to fetch Kite summary.")
        data = resp.get("data")
        return True, (dict(data) if isinstance(data, dict) else {}), "OK"

    def get_margins(self, segment: str = "equity") -> Tuple[bool, Dict[str, Any], str]:
        clean_seg = str(segment or "").strip().lower()
        if clean_seg not in _VALID_SEGMENTS:
            raise ValueError(f"Unsupported margin segment: {segment!r}")
        resp = self._run_json(["user", "margins", "--segment", clean_seg])
        if not resp.get("ok"):
            return False, {}, str((resp.get("error") or {}).get("message") or "Unable to fetch Kite margins.")
        data = resp.get("data")
        return True, (dict(data) if isinstance(data, dict) else {}), "OK"

    def get_orders(self) -> Tuple[bool, List[Dict[str, Any]], str]:
        resp = self._run_json(["orders", "list"])
        if not resp.get("ok"):
            return False, [], str((resp.get("error") or {}).get("message") or "Unable to fetch Kite orders.")
        data = resp.get("data")
        return True, (list(data) if isinstance(data, list) else []), "OK"

    def preview_order(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        order_type: str = "MARKET",
        product: str = "CNC",
        price: Optional[float] = None,
        trigger_price: Optional[float] = None,
        validity: str = "DAY",
        variety: str = "regular",
    ) -> Dict[str, Any]:
        """
        Execute a strict DRY-RUN order preview through `kite orders place --dry-run`.
        Never passes `--confirm`; safe for paper-trading verification and audit logging.
        """
        kite_sym = to_kite_instrument(symbol)
        exchange, tradingsymbol = _validate_kite_instrument(kite_sym, allow_space=False)

        clean_variety = str(variety or "").strip().lower()
        if clean_variety not in _VALID_VARIETIES:
            raise ValueError(f"Unsupported variety: {variety!r}")
        clean_validity = str(validity or "").strip().upper()
        if clean_validity not in _VALID_VALIDITIES:
            raise ValueError(f"Unsupported validity: {validity!r}")
        raw_side = str(side or "").strip().upper()
        if raw_side not in ("BUY", "SELL", "SHORT"):
            raise ValueError(f"Unsupported side: {side!r}")
        clean_side = "SELL" if raw_side in ("SELL", "SHORT") else "BUY"
        clean_type = str(order_type or "").strip().upper()
        if clean_type not in _VALID_ORDER_TYPES:
            raise ValueError(f"Unsupported order_type: {order_type!r}")
        clean_prod = str(product or "").strip().upper()
        if clean_prod not in _VALID_PRODUCTS:
            raise ValueError(f"Unsupported product: {product!r}")
        qty_i = _require_positive_int("quantity", quantity)
        clean_price = _require_positive_float("price", price) if price is not None else None
        clean_trigger = _require_positive_float("trigger_price", trigger_price) if trigger_price is not None else None

        args = [
            "orders",
            "place",
            "--variety",
            clean_variety,
            "--exchange",
            exchange,
            "--tradingsymbol",
            tradingsymbol,
            "--transaction-type",
            clean_side,
            "--order-type",
            clean_type,
            "--quantity",
            str(qty_i),
            "--product",
            clean_prod,
            "--validity",
            clean_validity,
            "--dry-run",
        ]
        if clean_type in ("MARKET", "SL-M"):
            args.extend(["--market-protection", "-1"])
        if clean_price is not None and clean_type in ("LIMIT", "SL"):
            args.extend(["--price", f"{clean_price:.2f}"])
        if clean_trigger is not None and clean_type in ("SL", "SL-M"):
            args.extend(["--trigger-price", f"{clean_trigger:.2f}"])

        resp = self._run_json(args)
        return {
            "dry_run": True,
            "exchange": exchange,
            "tradingsymbol": tradingsymbol,
            "side": clean_side,
            "quantity": qty_i,
            "order_type": clean_type,
            "product": clean_prod,
            "cli_ok": bool(resp.get("ok")),
            "payload": resp.get("data") if resp.get("ok") else resp.get("error"),
        }

    def stream_ticks_snapshot(
        self,
        symbol: str,
        *,
        limit: int = 5,
        timeout_seconds: int = 6,
    ) -> Dict[str, Any]:
        """
        Capture a bounded live tick snapshot via `kite --json stream ticks <EXCHANGE:SYMBOL>`.
        Strictly enforces positive --limit and --timeout-seconds so the command always terminates.
        """
        ks = to_kite_instrument(symbol)
        if not ks:
            return {"ok": False, "error": {"type": "InvalidSymbol", "message": "Empty symbol."}}
        try:
            exch, ts = _validate_kite_instrument(ks, allow_space=True)
            ks = f"{exch}:{ts}"
        except ValueError as exc:
            return {"ok": False, "error": {"type": "InvalidSymbol", "message": str(exc)}}
        eff_limit = _clamp_int("limit", limit, 1, 20, 5)
        eff_timeout = _clamp_int("timeout_seconds", timeout_seconds, 2, 15, 6)
        resp = self._run_json(
            ["stream", "ticks", ks, "--limit", str(eff_limit), "--timeout-seconds", str(eff_timeout)],
            timeout=float(eff_timeout) + 3.0,
        )
        if not resp.get("ok"):
            return {"ok": False, "instrument": ks, "error": resp.get("error")}
        return {"ok": True, "instrument": ks, "data": resp.get("data")}


def launch_kite_terminal(
    mode: str = "tui",
    symbol: Optional[str] = None,
    explicit_path: Optional[str] = None,
) -> Tuple[bool, str]:
    """
    Open the Zerodha Kite CLI in a new user-owned terminal window (`tui`, `shell`, or `login`).

    Only intended for explicit interactive UI clicks by the user so they can view
    Zerodha's live terminal UI or run `kite auth login` directly.
    """
    clean_mode = str(mode or "tui").strip().lower()
    if clean_mode not in ("tui", "shell", "login"):
        return False, f"Unsupported Kite launch mode: {mode!r}"

    kite_bin = resolve_kite_binary(explicit_path)
    if not kite_bin:
        return False, "Kite CLI executable not found. Install Zerodha kite CLI or set KITE_CLI_PATH."

    bin_dir = os.path.dirname(os.path.abspath(kite_bin))
    kite_sym = to_kite_instrument(symbol) if symbol else "NSE:NIFTY 50"
    if not _LAUNCH_SYM_RE.fullmatch(kite_sym):
        return False, f"Invalid symbol for Kite terminal launch: {symbol!r}"
    if _CONTROL_CHARS_RE.search(bin_dir) or _CONTROL_CHARS_RE.search(kite_bin):
        return False, "Invalid control characters in Kite CLI binary path."

    if os.name == "nt":
        create_console = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
        try:
            if clean_mode == "tui":
                proc = subprocess.Popen(
                    [kite_bin, "tui"],
                    cwd=bin_dir or None,
                    creationflags=create_console,
                )
                return True, f"Opened Zerodha Kite TUI window (PID {proc.pid})."

            ps_exe = shutil.which("powershell") or "powershell.exe"
            # Pass dynamic paths and symbol through env vars to avoid PowerShell parsing/smart-quote injection
            child_env = os.environ.copy()
            child_env["KITE_DIR"] = bin_dir
            child_env["KITE_BIN"] = kite_bin
            child_env["KITE_SYM"] = kite_sym
            if clean_mode == "login":
                ps_cmd = (
                    "$env:PATH = $env:KITE_DIR + ';' + $env:PATH; "
                    "Write-Host 'Zerodha Kite CLI Interactive Login (credentials stay local to kite.exe)' -ForegroundColor Cyan; "
                    "& $env:KITE_BIN auth login"
                )
            else:
                ps_cmd = (
                    "$env:PATH = $env:KITE_DIR + ';' + $env:PATH; "
                    "Write-Host 'Zerodha Kite CLI Shell Ready' -ForegroundColor Cyan; "
                    "Write-Host ('Quick commands: kite doctor | kite tui | kite portfolio holdings | kite orders list | kite stream ticks ' + $env:KITE_SYM + ' --limit 20 --timeout-seconds 30') -ForegroundColor DarkGray; "
                    "& $env:KITE_BIN doctor"
                )
            proc = subprocess.Popen(
                [ps_exe, "-NoExit", "-Command", ps_cmd],
                env=child_env,
                creationflags=create_console,
            )
            label = "Kite Auth Login terminal" if clean_mode == "login" else "Interactive Kite CLI PowerShell"
            return True, f"Opened {label} window (PID {proc.pid})."
        except Exception as exc:
            return False, f"Failed to open Zerodha Kite terminal window: {exc}"

    return False, f"Run in your terminal: `{kite_bin}` ({clean_mode})"
