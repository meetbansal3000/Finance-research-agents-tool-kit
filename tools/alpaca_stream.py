"""
tools/alpaca_stream.py
Tier 2 Real-Time Alpaca Market Data WebSocket Stream (IEX).

Connects to wss://stream.data.alpaca.markets/v2/iex in a background daemon thread,
maintaining sub-50ms in-memory trade & quote prices and triggering optional tick callbacks
for instant stop-loss and profit-lock reactions.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

DEFAULT_ALPACA_STREAM_URL = "wss://stream.data.alpaca.markets/v2/iex"
DEFAULT_MAX_QUOTE_SPREAD_PCT = 0.025
DEFAULT_MAX_TRADE_DEV_PCT = 0.025
DEFAULT_TRADE_REF_MAX_AGE_SECONDS = 1800.0
_ET_TZ = ZoneInfo("America/New_York")


def _to_alpaca_wire_symbol(sym: str) -> str:
    """Normalize share-class ticker variants (e.g. BRK-B -> BRK.B) for Alpaca Data/Stream."""
    s = str(sym or "").strip().upper()
    if s == "BRK":
        return "BRK.B"
    if "-" in s and len(s) <= 7:
        base, suffix = s.split("-", 1)
        if 1 <= len(base) <= 5 and len(suffix) == 1 and base.isalpha() and suffix.isalpha():
            return f"{base}.{suffix}"
    return s


class AlpacaMarketStream:
    """Thread-safe background WebSocket stream client for Alpaca IEX equities data."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        stream_url: Optional[str] = None,
        on_tick: Optional[Callable[[str, float], None]] = None,
        max_quote_spread_pct: float = DEFAULT_MAX_QUOTE_SPREAD_PCT,
        max_trade_dev_pct: float = DEFAULT_MAX_TRADE_DEV_PCT,
    ):
        self.api_key = (api_key or os.getenv("APCA_API_KEY_ID", "")).strip()
        self.secret_key = (secret_key or os.getenv("APCA_API_SECRET_KEY", "")).strip()
        self.stream_url = (stream_url or os.getenv("APCA_STREAM_URL") or DEFAULT_ALPACA_STREAM_URL).strip()
        self.on_tick = on_tick
        self.max_quote_spread_pct = float(max_quote_spread_pct)
        self.max_trade_dev_pct = float(max_trade_dev_pct)

        self._lock = threading.Lock()
        self._prices: Dict[str, Tuple[float, float]] = {}  # symbol -> (price, monotonic_ts)
        self._last_trades: Dict[str, Tuple[float, float]] = {}  # symbol -> (trade_price, monotonic_ts)
        self._last_trade_dates: Dict[str, str] = {}  # symbol -> ET YYYY-MM-DD when `"t"` provided
        self._symbols: Set[str] = set()
        self._authenticated = False
        self._connected = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_error: Optional[str] = None
        self._msg_count = 0
        self._filtered_quotes = 0

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.secret_key)

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._connected and self._authenticated

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "configured": self.is_configured,
                "connected": self._connected,
                "authenticated": self._authenticated,
                "subscribed_count": len(self._symbols),
                "symbols": sorted(self._symbols),
                "cached_prices": len(self._prices),
                "messages_received": self._msg_count,
                "filtered_quotes": self._filtered_quotes,
                "last_error": self._last_error,
            }

    def get_fresh_prices(self, symbols: Iterable[str], max_age_seconds: float = 10.0) -> Dict[str, float]:
        now = time.monotonic()
        out: Dict[str, float] = {}
        with self._lock:
            for s in symbols:
                sym = str(s).strip().upper()
                wire_sym = _to_alpaca_wire_symbol(sym)
                item = self._prices.get(sym) or self._prices.get(wire_sym)
                if item and (now - item[1]) <= max_age_seconds and item[0] > 0:
                    out[sym] = item[0]
        return out

    def update_subscriptions(self, symbols: Iterable[str]) -> None:
        clean = {_to_alpaca_wire_symbol(s) for s in symbols if str(s).strip() and "=" not in str(s)}
        with self._lock:
            self._symbols = clean

    def process_stream_payload(self, raw_message: str) -> int:
        """
        Parse an Alpaca WebSocket JSON array payload, updating live trade/quote prices
        and invoking on_tick(symbol, price). Filters out phantom IEX quote midpoints
        when bid-ask spread > 2.5% or midpoint deviates > 2.5% from last trade price.
        Returns count of price updates processed.
        """
        try:
            events = json.loads(raw_message)
        except Exception:
            return 0
        if isinstance(events, dict):
            events = [events]
        if not isinstance(events, list):
            return 0

        updates: List[Tuple[str, float]] = []
        now = time.monotonic()
        with self._lock:
            self._msg_count += len(events)
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                ev_type = ev.get("T")
                if ev_type == "success" and ev.get("msg") == "authenticated":
                    self._authenticated = True
                elif ev_type == "error":
                    self._last_error = f"{ev.get('code')}: {ev.get('msg')}"
                elif ev_type == "t":  # Trade tick
                    sym = str(ev.get("S") or "").strip().upper()
                    px = float(ev.get("p") or 0.0)
                    if sym and px > 0:
                        self._last_trades[sym] = (px, now)
                        ev_date = self._extract_et_date(ev.get("t"))
                        if ev_date:
                            self._last_trade_dates[sym] = ev_date
                        self._prices[sym] = (px, now)
                        updates.append((sym, px))
                elif ev_type == "q":  # Quote tick (mid) with wide-spread & trade-deviation guard
                    sym = str(ev.get("S") or "").strip().upper()
                    bp = float(ev.get("bp") or 0.0)
                    ap = float(ev.get("ap") or 0.0)
                    if not sym or bp <= 0 or ap <= 0 or ap < bp:
                        continue
                    mid = (bp + ap) / 2.0
                    spread_pct = (ap - bp) / mid if mid > 0 else float("inf")
                    if spread_pct > self.max_quote_spread_pct:
                        self._filtered_quotes += 1
                        continue
                    ev_date = self._extract_et_date(ev.get("t"))
                    last_trade = self._last_trades.get(sym)
                    if last_trade:
                        prev_date = self._last_trade_dates.get(sym)
                        expired_age = (now - last_trade[1]) > DEFAULT_TRADE_REF_MAX_AGE_SECONDS
                        date_rolled = bool(ev_date and prev_date and ev_date != prev_date)
                        if expired_age or date_rolled:
                            self._last_trades.pop(sym, None)
                            self._last_trade_dates.pop(sym, None)
                            last_trade = None
                    if last_trade and last_trade[0] > 0:
                        dev_pct = abs(mid - last_trade[0]) / last_trade[0]
                        if dev_pct > self.max_trade_dev_pct:
                            self._filtered_quotes += 1
                            continue
                    self._prices[sym] = (mid, now)
                    updates.append((sym, mid))

        if self.on_tick and updates:
            for sym, px in updates:
                try:
                    self.on_tick(sym, px)
                except Exception:
                    pass
        return len(updates)

    @staticmethod
    def _extract_et_date(raw_t: Any) -> str:
        txt = str(raw_t or "").strip()
        if not txt:
            return ""
        try:
            import datetime
            dt_v = datetime.datetime.fromisoformat(txt.replace("Z", "+00:00"))
            if dt_v.tzinfo is None:
                dt_v = dt_v.replace(tzinfo=datetime.timezone.utc)
            return dt_v.astimezone(_ET_TZ).date().isoformat()
        except Exception:
            return ""

    async def _run_loop(self) -> None:
        import websockets

        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(self.stream_url, ping_interval=20, ping_timeout=20) as ws:
                    with self._lock:
                        self._connected = True
                        self._last_error = None
                    backoff = 1.0

                    # Authenticate
                    await ws.send(json.dumps({
                        "action": "auth",
                        "key": self.api_key,
                        "secret": self.secret_key,
                    }))

                    subscribed: Set[str] = set()
                    while not self._stop_event.is_set():
                        with self._lock:
                            desired = set(self._symbols)
                            is_auth = self._authenticated
                        if is_auth and desired != subscribed:
                            to_add = sorted(desired - subscribed)
                            to_rem = sorted(subscribed - desired)
                            if to_add:
                                await ws.send(json.dumps({"action": "subscribe", "trades": to_add, "quotes": to_add}))
                            if to_rem:
                                await ws.send(json.dumps({"action": "unsubscribe", "trades": to_rem, "quotes": to_rem}))
                            subscribed = desired

                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                            self.process_stream_payload(str(raw))
                        except asyncio.TimeoutError:
                            continue
            except Exception as exc:
                with self._lock:
                    self._connected = False
                    self._authenticated = False
                    self._last_error = str(exc)[:180]
                if self._stop_event.is_set():
                    break
                await asyncio.sleep(backoff)
                backoff = min(15.0, backoff * 2.0)

    def start(self, symbols: Optional[Iterable[str]] = None) -> bool:
        if not self.is_configured:
            return False
        if symbols is not None:
            self.update_subscriptions(symbols)
        if self._thread and self._thread.is_alive():
            return True
        self._stop_event.clear()

        def _runner():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(self._run_loop())
            finally:
                loop.close()

        self._thread = threading.Thread(target=_runner, daemon=True, name="alpaca-iex-stream")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            self._connected = False
            self._authenticated = False


_GLOBAL_STREAM: Optional[AlpacaMarketStream] = None


def get_alpaca_stream() -> AlpacaMarketStream:
    """Return singleton AlpacaMarketStream instance."""
    global _GLOBAL_STREAM
    if _GLOBAL_STREAM is None:
        _GLOBAL_STREAM = AlpacaMarketStream()
    return _GLOBAL_STREAM
