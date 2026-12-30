"""Meridian Terminal MarketDataProvider adapter for Indian markets (Kite + yfinance)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from typing import Any, Dict, List, Optional, Sequence

from terminal.cache import SQLiteTTLCache
from terminal.config import TerminalConfig, get_config
from terminal.providers.base import MarketDataProvider, OHLCVBar, TickEvent
from tools.india_market import (
    INDIA_INDICES_KITE_TO_YF,
    HybridIndiaMarketService,
    _normalize_interval,
    _parse_timestamp_to_epoch,
    to_kite_symbol,
)

KITE_TIMEFRAMES: Dict[str, str] = {
    "1m": "minute",
    "5m": "5minute",
    "15m": "15minute",
    "1h": "60minute",
    "1D": "day",
}


def _compute_lookback_days(tf: str, limit: int) -> int:
    if tf == "1D":
        return max(14, int(limit * 1.7) + 7)
    if tf == "1h":
        return max(7, int(limit / 6) + 5)
    if tf == "15m":
        return max(5, int(limit / 24) + 4)
    if tf == "5m":
        return max(4, int(limit / 72) + 3)
    return max(3, int(limit / 360) + 3)


def _infer_asset_class(kite_sym: str) -> str:
    if kite_sym in INDIA_INDICES_KITE_TO_YF:
        return "index"
    if kite_sym.startswith(("NFO:", "BFO:")):
        return "derivative"
    if kite_sym.startswith("MCX:"):
        return "commodity"
    return "equity"


class KiteMarketProvider(MarketDataProvider):
    """Async Terminal provider wrapping ``HybridIndiaMarketService``."""

    def __init__(
        self,
        market_service: Optional[HybridIndiaMarketService] = None,
        config: Optional[TerminalConfig] = None,
        cache: Optional[SQLiteTTLCache] = None,
    ) -> None:
        self.config = config or get_config()
        self.cache = cache
        self.market_service = market_service or HybridIndiaMarketService()

    def status(self) -> Dict[str, Any]:
        """Return hybrid Kite/yfinance status and IST market state."""
        return self.market_service.status()

    async def get_bars(
        self,
        symbol: str,
        timeframe: str = "1D",
        limit: int = 300,
    ) -> Dict[str, Any]:
        """Fetch normalized ``OHLCVBar`` history for an Indian symbol."""
        norm_sym = to_kite_symbol(symbol)
        tf = _normalize_interval(timeframe)
        limit = max(1, min(int(limit), 10000))
        warnings: List[str] = []

        if not norm_sym:
            return {
                "symbol": "",
                "timeframe": tf,
                "bars": [],
                "warnings": ["Symbol must not be empty"],
                "source": "yfinance_india",
            }

        cache_key = f"india:bars:{norm_sym}:{tf}:{limit}"
        if self.cache is not None:
            cached = self.cache.get(cache_key)
            if cached is not None:
                return {
                    "symbol": norm_sym,
                    "timeframe": tf,
                    "bars": [OHLCVBar(**b) for b in cached.get("bars", [])],
                    "warnings": list(cached.get("warnings", [])),
                    "source": str(cached.get("source") or "yfinance_india"),
                }

        days = _compute_lookback_days(tf, limit)
        try:
            raw_bars = await asyncio.to_thread(
                self.market_service.get_historical_bars,
                norm_sym,
                tf,
                days,
            )
        except Exception as exc:
            warnings.append(f"India market bars error for {norm_sym}: {exc}")
            raw_bars = []

        bars: List[OHLCVBar] = []
        detected_source = "yfinance_india"
        for row in raw_bars:
            if not isinstance(row, dict):
                continue
            ts = int(row.get("time") or _parse_timestamp_to_epoch(row.get("timestamp")))
            if ts <= 0:
                continue
            if row.get("source") == "kite":
                detected_source = "kite"
            bars.append(
                OHLCVBar(
                    time=ts,
                    open=float(row.get("open", 0.0)),
                    high=float(row.get("high", 0.0)),
                    low=float(row.get("low", 0.0)),
                    close=float(row.get("close", 0.0)),
                    volume=float(row.get("volume", 0.0)),
                    symbol=norm_sym,
                    timeframe=tf,
                )
            )

        bars.sort(key=lambda b: b.time)
        if len(bars) > limit:
            bars = bars[-limit:]

        if not bars:
            warnings.append(f"No historical bars returned for {norm_sym} ({tf})")
            try:
                st = await asyncio.to_thread(self.market_service.status)
                if st.get("session_active"):
                    detected_source = "kite"
            except Exception:
                pass
        elif self.cache is not None:
            ttl = 60 if tf == "1D" else 15
            self.cache.set(
                cache_key,
                {
                    "bars": [b.model_dump() for b in bars],
                    "warnings": warnings,
                    "source": detected_source,
                },
                ttl_seconds=ttl,
            )

        return {
            "symbol": norm_sym,
            "timeframe": tf,
            "bars": bars,
            "warnings": warnings,
            "source": detected_source,
        }

    @staticmethod
    def quote_to_tick(quote: Dict[str, Any]) -> Optional[TickEvent]:
        """Convert a normalized quote dict from ``HybridIndiaMarketService`` into a ``TickEvent``."""
        if not isinstance(quote, dict):
            return None
        price = float(quote.get("last_price") or 0.0)
        if price <= 0:
            return None
        kite_sym = to_kite_symbol(str(quote.get("kite_symbol") or quote.get("symbol") or ""))
        if not kite_sym:
            return None
        raw_source = str(quote.get("source") or "yfinance_india")
        source = "kite" if raw_source == "kite" else "yfinance_india"
        epoch = _parse_timestamp_to_epoch(quote.get("timestamp"))
        ts = float(epoch) if epoch > 0 else dt.datetime.now(dt.timezone.utc).timestamp()
        return TickEvent(
            symbol=kite_sym,
            price=price,
            size=float(quote.get("volume") or 0.0),
            timestamp=ts,
            asset_class=_infer_asset_class(kite_sym),
            source=source,
        )

    async def get_tick(self, symbol: str) -> Optional[TickEvent]:
        """Fetch a single normalized ``TickEvent`` for an Indian symbol."""
        quote = await asyncio.to_thread(self.market_service.get_quote, symbol)
        return self.quote_to_tick(quote)

    async def get_batch_ticks(self, symbols: Sequence[str]) -> Dict[str, TickEvent]:
        """Fetch normalized ``TickEvent`` objects for multiple Indian symbols."""
        quotes = await asyncio.to_thread(self.market_service.get_batch_quotes, list(symbols))
        ticks: Dict[str, TickEvent] = {}
        for sym, quote in quotes.items():
            tick = self.quote_to_tick(quote)
            if tick is not None:
                ticks[sym] = tick
        return ticks

    def parse_tick_message(self, raw_payload: Any) -> List[TickEvent]:
        """Parse ``kite --json stream ticks`` payloads into normalized ``TickEvent`` objects."""
        if isinstance(raw_payload, str):
            try:
                data = json.loads(raw_payload)
            except Exception:
                return []
        else:
            data = raw_payload

        if isinstance(data, dict) and isinstance(data.get("ticks"), list):
            rows = data["ticks"]
        elif isinstance(data, list):
            rows = data
        elif isinstance(data, dict):
            rows = [data]
        else:
            return []

        ticks: List[TickEvent] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            price = float(row.get("last_price") or row.get("price") or 0.0)
            if price <= 0:
                continue
            sym_raw = row.get("instrument") or row.get("tradingsymbol") or row.get("symbol") or ""
            kite_sym = to_kite_symbol(str(sym_raw)) if sym_raw else f"TOKEN:{row.get('instrument_token', '')}"
            epoch = _parse_timestamp_to_epoch(row.get("timestamp") or row.get("exchange_timestamp"))
            ts = float(epoch) if epoch > 0 else dt.datetime.now(dt.timezone.utc).timestamp()
            ticks.append(
                TickEvent(
                    symbol=kite_sym,
                    price=price,
                    size=float(row.get("last_quantity") or row.get("volume") or 0.0),
                    timestamp=ts,
                    asset_class=_infer_asset_class(kite_sym),
                    source="kite",
                )
            )
        return ticks
