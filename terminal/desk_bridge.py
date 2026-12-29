"""
terminal/desk_bridge.py - Strictly Read-Only Portfolio & Risk Bridge for Meridian Terminal.

Read-Only Invariant:
- NEVER opens `journal/paper_portfolio.json` (or any watchlist file) in write/append mode.
- NEVER creates `journal/paper_portfolio.json` or its parent directory if missing.
- NEVER mutates portfolio state on disk.
- Reuses read-only loaders (`load_portfolio_state`, `_safe_read_json`) from `tools/desk_data_loader.py`.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from terminal.config import get_config
from tools.desk_data_loader import (
    DEFAULT_JOURNAL_DIR,
    PROJECT_ROOT,
    _empty_portfolio_state,
    validate_runtime_payload,
)
from tools.risk_engine import build_risk_telemetry

logger = logging.getLogger(__name__)

DEFAULT_WATCHLIST_FILE = PROJECT_ROOT / "trader" / "watchlist.json"
DEFAULT_DYNAMIC_WATCHLIST_FILE = DEFAULT_JOURNAL_DIR / "dynamic_watchlist.json"
DEFAULT_MACRO_PARQUET_FILE = PROJECT_ROOT / "data" / "lake" / "macro_daily.parquet"
DEFAULT_CORE_WATCHLIST: tuple[str, ...] = (
    "SPY",
    "QQQ",
    "NVDA",
    "AAPL",
    "MSFT",
    "BTC/USD",
    "ETH/USD",
)

_OVERLAY_COLORS: Dict[str, str] = {
    "entry": "#f59e0b",
    "stop_loss": "#ef4444",
    "take_profit": "#10b981",
}


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
        if num != num:
            return default
        return num
    except (TypeError, ValueError):
        return default


def _optional_positive_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
        if num != num or num <= 0:
            return None
        return round(num, 6)
    except (TypeError, ValueError):
        return None


def _normalize_symbol(symbol: Any) -> str:
    return str(symbol or "").strip().upper()


def _canonical_match_key(symbol: str) -> str:
    """Normalize symbol for cross-format matching (e.g. BTC/USD <-> BTC-USD <-> BTCUSD)."""
    sym = _normalize_symbol(symbol)
    if "/" in sym:
        return sym.replace("/", "")
    if "-" in sym:
        parts = sym.split("-", 1)
        if len(parts) == 2 and parts[1] in ("USD", "USDT", "USDC", "EUR", "GBP"):
            return f"{parts[0]}{parts[1]}"
    return sym


def _symbols_match(pos_symbol: str, query_symbol: str) -> bool:
    p_norm = _normalize_symbol(pos_symbol)
    q_norm = _normalize_symbol(query_symbol)
    if not p_norm or not q_norm:
        return False
    if p_norm == q_norm:
        return True
    return _canonical_match_key(p_norm) == _canonical_match_key(q_norm)


def _extract_symbols_from_watchlist_payload(payload: Any) -> List[str]:
    """Extract normalized ticker symbols from diverse watchlist JSON schemas (read-only)."""
    extracted: List[str] = []

    def _add(raw_sym: Any) -> None:
        sym = _normalize_symbol(raw_sym)
        if sym:
            extracted.append(sym)

    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, str):
                _add(item)
            elif isinstance(item, dict):
                _add(item.get("symbol") or item.get("ticker"))
    elif isinstance(payload, dict):
        for key in ("symbols", "tickers", "watchlist", "hits", "items", "universe"):
            val = payload.get(key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        _add(item)
                    elif isinstance(item, dict):
                        _add(item.get("symbol") or item.get("ticker"))
            elif isinstance(val, dict):
                for sub_key in val.keys():
                    _add(sub_key)
    return extracted


def _read_json_readonly(
    path: Path,
    *,
    max_retries: int = 3,
    backoff_seconds: float = 0.05,
) -> Optional[Any]:
    """
    Strictly read-only JSON loader with up to `max_retries` short retries on transient
    `JSONDecodeError` / `OSError` (e.g., while `fast_risk_daemon.py` is mid-write).
    Never acquires a write lock and never creates or modifies files on disk.
    """
    raw_p = str(path)
    if "\x00" in raw_p:
        return None
    norm_p = os.path.normpath(os.path.abspath(raw_p))
    if not os.path.isfile(norm_p):
        return None

    for attempt in range(max_retries + 1):
        try:
            with open(norm_p, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (json.JSONDecodeError, OSError) as exc:
            if attempt < max_retries:
                time.sleep(backoff_seconds)
                continue
            logger.warning(
                "Read-only JSON load failed at %s after %d attempt(s): %s",
                norm_p,
                max_retries + 1,
                exc,
            )
            return None
        except Exception as exc:
            logger.warning("Unexpected error reading JSON at %s: %s", norm_p, exc)
            return None
    return None


def _resolve_default_portfolio_file() -> Path:
    env_override = (os.environ.get("MERIDIAN_PORTFOLIO_FILE") or "").strip()
    if env_override:
        return Path(env_override)
    try:
        cfg = get_config()
        for attr in ("meridian_portfolio_file", "portfolio_file"):
            candidate = getattr(cfg, attr, None)
            if candidate:
                return Path(candidate)
    except Exception:
        pass
    return DEFAULT_JOURNAL_DIR / "paper_portfolio.json"


class DeskBridge:
    """
    Strictly read-only bridge exposing live desk portfolio metrics, normalized positions,
    open orders, recent events, merged watchlist, and chart price overlays.
    """

    def __init__(
        self,
        portfolio_file: Optional[Union[str, Path]] = None,
        watchlist_file: Optional[Union[str, Path]] = None,
        macro_parquet_path: Optional[Union[str, Path]] = None,
    ):
        self.portfolio_file: Path = (
            Path(portfolio_file) if portfolio_file is not None else _resolve_default_portfolio_file()
        )
        self.watchlist_file: Path = (
            Path(watchlist_file) if watchlist_file is not None else DEFAULT_WATCHLIST_FILE
        )
        self.dynamic_watchlist_file: Path = DEFAULT_DYNAMIC_WATCHLIST_FILE
        self.macro_parquet_path: Path = (
            Path(macro_parquet_path) if macro_parquet_path is not None else DEFAULT_MACRO_PARQUET_FILE
        )

    def _read_t1_macro_snapshot(self) -> Optional[Dict[str, Any]]:
        """Read latest t-1 lagged VIXCLS and T10Y2Y from macro_daily.parquet (strictly read-only)."""
        if not self.macro_parquet_path.is_file():
            return None
        try:
            import pandas as pd

            df = pd.read_parquet(self.macro_parquet_path)
            if df is None or df.empty:
                return None
            if "date" in df.columns:
                df = df.sort_values("date")

            idx = -2 if len(df) >= 2 else -1
            as_of_raw = df["date"].iloc[idx] if "date" in df.columns else ""
            as_of = as_of_raw.strftime("%Y-%m-%d") if hasattr(as_of_raw, "strftime") else str(as_of_raw)[:10]

            def _t1_val(col: str) -> Optional[float]:
                if col not in df.columns:
                    return None
                series = pd.to_numeric(df[col], errors="coerce").ffill()
                val = series.iloc[idx]
                if pd.isna(val):
                    return None
                num = float(val)
                return round(num, 4) if num == num else None

            return {
                "as_of": as_of,
                "vix_t1": _t1_val("VIXCLS"),
                "t10y2y_t1": _t1_val("T10Y2Y"),
            }
        except Exception as exc:
            logger.debug("Read-only macro parquet load skipped: %s", exc)
            return None

    def _normalize_position(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        symbol = _normalize_symbol(raw.get("symbol"))
        side = str(raw.get("side") or "BUY").strip().upper()
        if side not in ("BUY", "SELL"):
            side = "BUY"

        qty = _safe_float(raw.get("quantity", raw.get("qty")), 0.0)
        entry_price = _safe_float(raw.get("entry_price"), 0.0)
        current_price = _safe_float(raw.get("current_price"), entry_price)
        if current_price <= 0 and entry_price > 0:
            current_price = entry_price

        multiplier = _safe_float(raw.get("multiplier"), 1.0) or 1.0
        cost_basis = _safe_float(raw.get("cost_basis"), abs(qty * entry_price * multiplier))

        raw_upnl = raw.get("unrealized_pnl")
        if raw_upnl is None and entry_price > 0 and qty != 0:
            direction = 1.0 if side == "BUY" else -1.0
            unrealized_pnl = round(direction * (current_price - entry_price) * qty * multiplier, 2)
        else:
            unrealized_pnl = round(_safe_float(raw_upnl, 0.0), 2)

        raw_upnl_pct = raw.get("unrealized_pnl_pct")
        if raw_upnl_pct is None:
            if cost_basis > 0:
                unrealized_pnl_pct = round((unrealized_pnl / cost_basis) * 100.0, 2)
            elif entry_price > 0:
                direction = 1.0 if side == "BUY" else -1.0
                unrealized_pnl_pct = round(direction * ((current_price - entry_price) / entry_price) * 100.0, 2)
            else:
                unrealized_pnl_pct = 0.0
        else:
            unrealized_pnl_pct = round(_safe_float(raw_upnl_pct, 0.0), 2)

        stop_loss = _optional_positive_float(
            raw.get("stop_loss_price") if raw.get("stop_loss_price") is not None else raw.get("stop_loss")
        )
        take_profit = _optional_positive_float(
            raw.get("take_profit_price") if raw.get("take_profit_price") is not None else raw.get("take_profit")
        )

        return {
            "position_id": str(raw.get("position_id") or ""),
            "symbol": symbol,
            "side": side,
            "qty": qty,
            "entry_price": round(entry_price, 6),
            "current_price": round(current_price, 6),
            "unrealized_pnl": unrealized_pnl,
            "unrealized_pnl_pct": unrealized_pnl_pct,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "asset_class": str(raw.get("asset_class") or "Equities"),
            "strategy_type": str(raw.get("strategy_type") or "Standard"),
        }

    def _build_recent_events(
        self,
        closed_trades: List[Dict[str, Any]],
        brokerage_events: List[Dict[str, Any]],
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []

        for trade in closed_trades:
            if not isinstance(trade, dict):
                continue
            sym = _normalize_symbol(trade.get("symbol"))
            side = str(trade.get("side") or "BUY").strip().upper()
            rpnl = round(_safe_float(trade.get("realized_pnl", trade.get("net_pnl")), 0.0), 2)
            exit_px = _safe_float(trade.get("exit_price"), 0.0)
            entry_px = _safe_float(trade.get("entry_price"), 0.0)
            ts = str(trade.get("closed_at") or trade.get("exit_timestamp") or trade.get("timestamp") or "")
            reason = str(trade.get("exit_reason") or trade.get("close_reason") or "CLOSED").strip()
            events.append(
                {
                    "event_type": "CLOSED_TRADE",
                    "symbol": sym,
                    "side": side,
                    "timestamp": ts,
                    "entry_price": entry_px,
                    "exit_price": exit_px,
                    "realized_pnl": rpnl,
                    "detail": f"{side} {sym} closed ({reason}) | PnL: {rpnl:+.2f}",
                }
            )

        for ev in brokerage_events:
            if not isinstance(ev, dict):
                continue
            sym = _normalize_symbol(ev.get("symbol"))
            ev_name = str(ev.get("event") or ev.get("event_type") or "EVENT").strip().upper()
            ts = str(ev.get("timestamp") or ev.get("created_at") or "")
            detail = str(ev.get("detail") or ev.get("message") or ev_name).strip()
            events.append(
                {
                    "event_type": ev_name,
                    "symbol": sym,
                    "side": str(ev.get("side") or "").strip().upper(),
                    "timestamp": ts,
                    "order_id": str(ev.get("order_id") or ""),
                    "detail": detail,
                }
            )

        events.sort(key=lambda item: str(item.get("timestamp") or ""), reverse=True)
        return events[:limit]

    def _build_watchlist(self, positions: List[Dict[str, Any]]) -> List[str]:
        merged: List[str] = []
        seen: set[str] = set()

        def _append_many(items: List[str]) -> None:
            for sym in items:
                norm = _normalize_symbol(sym)
                if norm and norm not in seen:
                    seen.add(norm)
                    merged.append(norm)

        # 1. Core default watchlist symbols (always present)
        _append_many(list(DEFAULT_CORE_WATCHLIST))

        # 2. Active portfolio position symbols
        _append_many([p["symbol"] for p in positions if p.get("symbol")])

        # 3. Configured watchlist file (read-only)
        if self.watchlist_file.is_file():
            wl_payload = _read_json_readonly(self.watchlist_file)
            if wl_payload is not None:
                _append_many(_extract_symbols_from_watchlist_payload(wl_payload))

        # 4. Dynamic watchlist file if present (read-only)
        if self.dynamic_watchlist_file.is_file() and self.dynamic_watchlist_file != self.watchlist_file:
            dyn_payload = _read_json_readonly(self.dynamic_watchlist_file)
            if dyn_payload is not None:
                _append_many(_extract_symbols_from_watchlist_payload(dyn_payload))

        return merged

    def _load_portfolio_state_readonly(self) -> Dict[str, Any]:
        """Load portfolio JSON strictly read-only with transient retry protection."""
        base = _empty_portfolio_state()
        raw = _read_json_readonly(self.portfolio_file, max_retries=3, backoff_seconds=0.05)
        if not isinstance(raw, dict):
            return base

        validate_runtime_payload("paper_portfolio", raw, strict=False)
        merged = {**base, **raw, "_data_source": "local_journal"}
        for list_key in ("positions", "open_orders", "closed_trades", "brokerage_events"):
            if not isinstance(merged.get(list_key), list):
                merged[list_key] = []
        return merged

    def get_desk_state(self) -> Dict[str, Any]:
        """
        Read current portfolio state and watchlists in strictly read-only mode.
        Never creates or modifies any file on disk.
        """
        warnings: List[str] = []
        file_exists_on_disk = self.portfolio_file.is_file()

        raw_state = self._load_portfolio_state_readonly()
        data_source = str(raw_state.get("_data_source") or "empty_fallback")
        portfolio_exists = bool(file_exists_on_disk and data_source != "empty_fallback")

        if not file_exists_on_disk:
            warnings.append(
                f"Portfolio file not found at {self.portfolio_file}; returning read-only empty fallback state."
            )
        elif not portfolio_exists:
            warnings.append(
                f"Portfolio file at {self.portfolio_file} could not be parsed; returning read-only fallback state."
            )

        raw_positions = raw_state.get("positions") if isinstance(raw_state.get("positions"), list) else []
        positions = [self._normalize_position(p) for p in raw_positions if isinstance(p, dict)]

        raw_orders = raw_state.get("open_orders") if isinstance(raw_state.get("open_orders"), list) else []
        open_orders = [dict(o) for o in raw_orders if isinstance(o, dict)]

        raw_closed = raw_state.get("closed_trades") if isinstance(raw_state.get("closed_trades"), list) else []
        raw_events = raw_state.get("brokerage_events") if isinstance(raw_state.get("brokerage_events"), list) else []
        recent_events = self._build_recent_events(raw_closed, raw_events)

        watchlist = self._build_watchlist(positions)

        desk_state: Dict[str, Any] = {
            "equity": round(_safe_float(raw_state.get("total_equity"), 0.0), 2),
            "cash": round(_safe_float(raw_state.get("cash_balance"), 0.0), 2),
            "initial_cash": round(_safe_float(raw_state.get("initial_cash"), 0.0), 2),
            "unrealized_pnl": round(_safe_float(raw_state.get("total_unrealized_pnl"), 0.0), 2),
            "realized_pnl": round(_safe_float(raw_state.get("total_realized_pnl"), 0.0), 2),
            "currency_symbol": str(raw_state.get("currency_symbol") or "$"),
            "positions": positions,
            "open_orders": open_orders,
            "recent_events": recent_events,
            "watchlist": watchlist,
            "portfolio_exists": portfolio_exists,
            "warnings": warnings,
        }
        macro_snapshot = self._read_t1_macro_snapshot()
        desk_state["risk_telemetry"] = build_risk_telemetry(desk_state, macro_snapshot=macro_snapshot)
        return desk_state

    def get_symbol_overlays(self, symbol: str) -> List[Dict[str, Any]]:
        """
        Return horizontal chart price line overlays (`entry`, `stop_loss`, `take_profit`)
        for open positions matching `symbol`.
        """
        query = _normalize_symbol(symbol)
        if not query:
            return []

        state = self.get_desk_state()
        overlays: List[Dict[str, Any]] = []

        for pos in state.get("positions", []):
            if not _symbols_match(pos.get("symbol", ""), query):
                continue
            side = str(pos.get("side") or "BUY").upper()
            qty = _safe_float(pos.get("qty"), 0.0)
            entry_px = _optional_positive_float(pos.get("entry_price"))
            sl_px = _optional_positive_float(pos.get("stop_loss"))
            tp_px = _optional_positive_float(pos.get("take_profit"))

            if entry_px is not None:
                overlays.append(
                    {
                        "price": entry_px,
                        "label": f"{side} ENTRY ({qty:g} @ {entry_px:.2f})",
                        "kind": "entry",
                        "color": _OVERLAY_COLORS["entry"],
                        "side": side,
                    }
                )
            if sl_px is not None:
                overlays.append(
                    {
                        "price": sl_px,
                        "label": f"SL ({sl_px:.2f})",
                        "kind": "stop_loss",
                        "color": _OVERLAY_COLORS["stop_loss"],
                        "side": side,
                    }
                )
            if tp_px is not None:
                overlays.append(
                    {
                        "price": tp_px,
                        "label": f"TP ({tp_px:.2f})",
                        "kind": "take_profit",
                        "color": _OVERLAY_COLORS["take_profit"],
                        "side": side,
                    }
                )

        return overlays
