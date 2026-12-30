"""Real-time market data fan-out hub and live OHLCV bar aggregator."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import random
import threading
import time
import uuid
import zlib
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from terminal.cache import SQLiteTTLCache
from terminal.config import TerminalConfig, get_config
from terminal.providers.alpaca_feed import (
    AlpacaMarketProvider,
    AlpacaStreamClient,
    normalize_timeframe,
)
from terminal.providers.base import OHLCVBar, TickEvent

logger = logging.getLogger(__name__)

TIMEFRAME_SECONDS: Dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "1D": 86400,
    "1W": 604800,
    "1M": 86400,
    "3M": 86400,
    "6M": 86400,
    "ALL": 2592000,
}

DEFAULT_TIMEFRAMES: Tuple[str, ...] = (
    "1m",
    "5m",
    "15m",
    "1h",
    "1D",
    "1W",
    "1M",
    "3M",
    "6M",
    "ALL",
)

_YF_VOLUME_PARAMS: Dict[str, Tuple[str, str]] = {
    "1D": ("2y", "1d"),
    "1W": ("5y", "1wk"),
    "1M": ("3mo", "1d"),
    "3M": ("6mo", "1d"),
    "6M": ("1y", "1d"),
    "ALL": ("max", "1mo"),
}


def _volume_bucket_key(ts: Any, timeframe: str) -> str:
    """Map a timestamp or pandas index entry to a cross-provider date/period key."""
    if isinstance(ts, (int, float)):
        d = dt.datetime.fromtimestamp(int(ts), tz=dt.timezone.utc).date()
    elif hasattr(ts, "date"):
        d = ts.date()
    else:
        return str(ts)[:10]
    if timeframe == "ALL":
        return f"{d.year:04d}-{d.month:02d}"
    if timeframe == "1W":
        iso = d.isocalendar()
        return f"{iso[0]:04d}-W{iso[1]:02d}"
    return f"{d.year:04d}-{d.month:02d}-{d.day:02d}"


def _fetch_yf_consolidated_volumes(symbol: str, timeframe: str) -> Dict[str, float]:
    """Fetch full-market consolidated US equity volumes from yfinance (sync, thread-safe)."""
    params = _YF_VOLUME_PARAMS.get(timeframe)
    if not params:
        return {}
    try:
        import yfinance as yf
    except Exception:
        return {}

    period, interval = params
    yf_sym = symbol.strip().upper().replace(".", "-")
    df = yf.Ticker(yf_sym).history(period=period, interval=interval, auto_adjust=False)
    if df is None or df.empty or "Volume" not in df.columns:
        return {}

    out: Dict[str, float] = {}
    for idx, vol in zip(df.index, df["Volume"]):
        try:
            v = float(vol)
        except (TypeError, ValueError):
            continue
        if v > 0.0:
            key = _volume_bucket_key(idx, timeframe)
            out[key] = max(out.get(key, 0.0), v)
    return out


_SIM_SEED_PRICES: Dict[str, float] = {
    "SPY": 585.0,
    "QQQ": 505.0,
    "NVDA": 135.0,
    "AAPL": 228.0,
    "MSFT": 425.0,
    "AMD": 145.0,
    "META": 590.0,
    "AMZN": 210.0,
    "TSLA": 340.0,
    "BTC/USD": 95000.0,
    "ETH/USD": 3300.0,
    "SOL/USD": 195.0,
}


def normalize_symbol(symbol: str) -> str:
    """Normalize ticker symbol for consistent lookup across equity and crypto."""
    s = symbol.strip().upper()
    for suffix in ("-USD", "-USDT", "-USDC"):
        if s.endswith(suffix):
            return f"{s[:-len(suffix)]}/{suffix[1:]}"
    return s


def is_crypto_symbol(symbol: str) -> bool:
    """Return True if the normalized symbol represents a crypto pair."""
    return "/" in normalize_symbol(symbol)


def _default_price_for_symbol(symbol: str) -> float:
    sym = normalize_symbol(symbol)
    if sym in _SIM_SEED_PRICES:
        return _SIM_SEED_PRICES[sym]
    crc = zlib.crc32(sym.encode("utf-8"))
    return round(40.0 + (crc % 450) + ((crc % 99) / 100.0), 2)


class LiveBarAggregator:
    """Maintains in-memory forming OHLCV bars per (symbol, timeframe) from ticks."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._forming: Dict[Tuple[str, str], OHLCVBar] = {}

    def seed_bars(self, symbol: str, timeframe: str, bars: List[OHLCVBar]) -> None:
        """Seed the aggregator with the latest historical bar for (symbol, timeframe)."""
        if timeframe not in TIMEFRAME_SECONDS or not bars:
            return
        sym = normalize_symbol(symbol)
        latest = max(bars, key=lambda b: int(b.time))
        with self._lock:
            existing = self._forming.get((sym, timeframe))
            if existing is None or int(latest.time) > int(existing.time):
                self._forming[(sym, timeframe)] = latest.model_copy(
                    update={"symbol": sym, "timeframe": timeframe}
                )
            elif int(latest.time) == int(existing.time) and float(latest.volume) > float(existing.volume):
                self._forming[(sym, timeframe)] = existing.model_copy(
                    update={"volume": float(latest.volume)}
                )

    def ingest_tick(
        self,
        tick: TickEvent,
        timeframes: Sequence[str] = DEFAULT_TIMEFRAMES,
    ) -> Dict[str, OHLCVBar]:
        """Update or roll over forming bars for each requested timeframe."""
        sym = normalize_symbol(tick.symbol)
        price = float(tick.price)
        size = float(tick.size or 0.0)
        ts = float(tick.timestamp)
        updated: Dict[str, OHLCVBar] = {}

        with self._lock:
            for tf in timeframes:
                tf_sec = TIMEFRAME_SECONDS.get(tf)
                if tf_sec is None:
                    continue
                key = (sym, tf)
                current = self._forming.get(key)
                if tf == "1W":
                    if current is not None and 0 <= (ts - int(current.time)) < 604800:
                        bucket = int(current.time)
                    else:
                        d_utc = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc)
                        monday = (d_utc - dt.timedelta(days=d_utc.weekday())).replace(
                            hour=0, minute=0, second=0, microsecond=0
                        )
                        bucket = int(monday.timestamp())
                elif tf == "ALL":
                    d_utc = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc)
                    if current is not None:
                        cur_utc = dt.datetime.fromtimestamp(int(current.time), tz=dt.timezone.utc)
                        if (cur_utc.year, cur_utc.month) == (d_utc.year, d_utc.month):
                            bucket = int(current.time)
                        else:
                            bucket = int(
                                d_utc.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
                            )
                    else:
                        bucket = int(
                            d_utc.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
                        )
                else:
                    bucket = int(ts // tf_sec) * tf_sec

                if current is not None and bucket < int(current.time):
                    # Ignore out-of-order stale ticks relative to the active candle.
                    continue

                if current is None or bucket > int(current.time):
                    bar = OHLCVBar(
                        time=bucket,
                        open=price,
                        high=price,
                        low=price,
                        close=price,
                        volume=size,
                        symbol=sym,
                        timeframe=tf,
                    )
                else:
                    bar = OHLCVBar(
                        time=bucket,
                        open=current.open,
                        high=max(current.high, price),
                        low=min(current.low, price),
                        close=price,
                        volume=round(float(current.volume) + size, 8),
                        symbol=sym,
                        timeframe=tf,
                    )

                self._forming[key] = bar
                updated[tf] = bar

        return updated

    def get_forming_bar(self, symbol: str, timeframe: str) -> Optional[OHLCVBar]:
        """Return the current forming bar for (symbol, timeframe), if any."""
        sym = normalize_symbol(symbol)
        with self._lock:
            bar = self._forming.get((sym, timeframe))
            return bar.model_copy() if bar is not None else None

    def stitch_bars(
        self,
        symbol: str,
        timeframe: str,
        history: List[OHLCVBar],
    ) -> List[OHLCVBar]:
        """Merge historical bars with the live forming bar, sorted and deduplicated by time."""
        sym = normalize_symbol(symbol)
        by_time: Dict[int, OHLCVBar] = {}
        for bar in history:
            t = int(bar.time)
            by_time[t] = bar.model_copy(update={"symbol": bar.symbol or sym, "timeframe": bar.timeframe or timeframe})

        forming = self.get_forming_bar(sym, timeframe)
        if forming is not None:
            by_time[int(forming.time)] = forming

        return [by_time[t] for t in sorted(by_time)]


@dataclass
class _ClientSubscription:
    client_id: str
    websocket: Any
    symbols: Set[str] = field(default_factory=set)
    timeframe: str = "1m"
    sim: bool = False


class MarketHub:
    """Single-upstream market stream fan-out hub with synthetic SIM mode."""

    def __init__(
        self,
        config: Optional[TerminalConfig] = None,
        cache: Optional[SQLiteTTLCache] = None,
        alpaca_provider: Optional[AlpacaMarketProvider] = None,
        stream_client: Optional[AlpacaStreamClient] = None,
        massive_provider: Optional[Any] = None,
        sim_interval: float = 0.1,
    ) -> None:
        self.config = config or get_config()
        self._owns_cache = cache is None
        self.cache = cache or SQLiteTTLCache(self.config.cache_db)
        self._owns_provider = alpaca_provider is None
        self.alpaca_provider = alpaca_provider or AlpacaMarketProvider(
            config=self.config,
            cache=self.cache,
        )
        self.massive_provider = massive_provider
        self.stream_client = stream_client
        self.aggregator = LiveBarAggregator()
        self._sim_interval = max(0.02, float(sim_interval))

        self._force_sim: bool = bool(getattr(self.config, "sim_mode", False))
        self._clients: Dict[str, _ClientSubscription] = {}
        self._ws_to_id: Dict[int, str] = {}
        self._clients_lock = asyncio.Lock()

        self._started = False
        self._upstream_connected = False
        self._sim_task: Optional[asyncio.Task[None]] = None
        self._stream_task: Optional[asyncio.Task[None]] = None
        self._vol_tasks: Dict[Tuple[str, str], asyncio.Task[None]] = {}
        self._last_prices: Dict[str, float] = {}
        self._sim_rng = random.Random(42)

    @property
    def sim_mode(self) -> bool:
        """True when SIM mode is forced or at least one connected client requested ?sim=1."""
        return self._force_sim or any(sub.sim for sub in self._clients.values())

    def enable_sim_mode(self) -> None:
        """Enable synthetic tick/bar generation and ensure the SIM loop runs."""
        self._force_sim = True
        self._ensure_sim_task()

    def disable_sim_mode(self) -> None:
        """Disable forced synthetic SIM mode (per-client ?sim=1 may still keep SIM active)."""
        self._force_sim = False

    def _ensure_sim_task(self) -> None:
        if not self._started:
            return
        if self._sim_task is None or self._sim_task.done():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._sim_task = loop.create_task(self._sim_loop(), name="market-hub-sim")

    def _has_alpaca_keys(self) -> bool:
        return bool(
            getattr(self.config, "alpaca_api_key", "")
            and getattr(self.config, "alpaca_secret_key", "")
        )

    async def start(self) -> None:
        """Start the MarketHub background loops (SIM generator and/or Alpaca stream)."""
        if self._started:
            return
        self._started = True

        if self.sim_mode:
            self._ensure_sim_task()

        if self.stream_client is not None or (self._has_alpaca_keys() and not self._force_sim):
            if self.stream_client is None:
                self.stream_client = AlpacaStreamClient(
                    config=self.config,
                    on_tick=self.publish_tick,
                )
            if hasattr(self.stream_client, "start"):
                await self.stream_client.start()
            else:
                self._stream_task = asyncio.create_task(self._run_upstream(), name="market-hub-upstream")

    async def stop(self) -> None:
        """Stop background tasks, close upstream stream, and release owned resources."""
        self._started = False
        for task in [self._sim_task, self._stream_task, *self._vol_tasks.values()]:
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._sim_task = None
        self._stream_task = None
        self._vol_tasks.clear()

        if self.stream_client is not None:
            for method_name in ("stop", "close"):
                stop_fn = getattr(self.stream_client, method_name, None)
                if callable(stop_fn):
                    try:
                        res = stop_fn()
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception as exc:  # pragma: no cover - defensive cleanup
                        logger.debug("Error stopping stream client: %s", exc)
                    break
        self._upstream_connected = False

        if self._owns_provider:
            for method_name in ("aclose", "close"):
                close_fn = getattr(self.alpaca_provider, method_name, None)
                if callable(close_fn):
                    try:
                        res = close_fn()
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception as exc:  # pragma: no cover
                        logger.debug("Error closing alpaca provider: %s", exc)
                    break

        if self._owns_cache:
            self.cache.close()

    async def _run_upstream(self) -> None:
        if self.stream_client is None:
            return
        try:
            self._upstream_connected = True
            if hasattr(self.stream_client, "run"):
                await self.stream_client.run()
            elif hasattr(self.stream_client, "connect"):
                await self.stream_client.connect()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Upstream AlpacaStreamClient stopped: %s", exc)
        finally:
            self._upstream_connected = False

    async def register_client(self, websocket: Any, sim: bool = False) -> str:
        """Register a WebSocket client with the hub and return its client ID."""
        client_id = uuid.uuid4().hex[:12]
        async with self._clients_lock:
            self._clients[client_id] = _ClientSubscription(
                client_id=client_id,
                websocket=websocket,
                sim=bool(sim),
            )
            self._ws_to_id[id(websocket)] = client_id
        if sim:
            self._ensure_sim_task()
        return client_id

    async def unregister_client(self, client_or_ws: Any) -> None:
        """Remove a WebSocket client by client ID or WebSocket object."""
        async with self._clients_lock:
            client_id = (
                client_or_ws
                if isinstance(client_or_ws, str)
                else self._ws_to_id.pop(id(client_or_ws), None)
            )
            if client_id and client_id in self._clients:
                sub = self._clients.pop(client_id)
                self._ws_to_id.pop(id(sub.websocket), None)

    def _resolve_client_locked(self, client_or_ws: Any) -> Optional[_ClientSubscription]:
        if isinstance(client_or_ws, str):
            return self._clients.get(client_or_ws)
        cid = self._ws_to_id.get(id(client_or_ws))
        return self._clients.get(cid) if cid else None

    async def subscribe(
        self,
        client_or_ws: Any,
        symbols: Sequence[str],
        timeframe: str = "1m",
    ) -> List[str]:
        """Subscribe a client to one or more symbols and an active bar timeframe."""
        normalized = [normalize_symbol(s) for s in symbols if s and s.strip()]
        try:
            tf = normalize_timeframe(timeframe)
        except ValueError:
            tf = "1m"

        async with self._clients_lock:
            sub = self._resolve_client_locked(client_or_ws)
            if sub is None:
                return []
            sub.symbols.update(normalized)
            sub.timeframe = tf

        if self.stream_client is not None and self._started and not self._force_sim and normalized:
            if hasattr(self.stream_client, "subscribe"):
                try:
                    await self.stream_client.subscribe(normalized)
                except Exception as exc:
                    logger.debug("Upstream subscribe failed: %s", exc)

        if self.sim_mode:
            self._ensure_sim_task()

        return normalized

    async def unsubscribe(self, client_or_ws: Any, symbols: Sequence[str]) -> List[str]:
        """Unsubscribe a client from the specified symbols."""
        normalized = [normalize_symbol(s) for s in symbols if s and s.strip()]
        async with self._clients_lock:
            sub = self._resolve_client_locked(client_or_ws)
            if sub is None:
                return []
            for sym in normalized:
                sub.symbols.discard(sym)
            remaining = self._subscribed_symbols_locked()

        to_drop = [sym for sym in normalized if sym not in remaining]
        if self.stream_client is not None and self._started and not self._force_sim and to_drop:
            if hasattr(self.stream_client, "unsubscribe"):
                try:
                    await self.stream_client.unsubscribe(to_drop)
                except Exception as exc:
                    logger.debug("Upstream unsubscribe failed: %s", exc)

        return normalized

    def _subscribed_symbols_locked(self) -> Set[str]:
        syms: Set[str] = set()
        for sub in self._clients.values():
            syms.update(sub.symbols)
        return syms

    def get_subscribed_symbols(self) -> List[str]:
        """Return sorted list of currently subscribed symbols across all clients."""
        syms: Set[str] = set()
        for sub in list(self._clients.values()):
            syms.update(sub.symbols)
        return sorted(syms)

    async def publish_tick(self, tick: TickEvent) -> None:
        """Aggregate a tick into forming bars and fan out tick + bar frames to subscribers."""
        sym = normalize_symbol(tick.symbol)
        norm_tick = tick.model_copy(update={"symbol": sym})
        self._last_prices[sym] = float(norm_tick.price)
        bars_by_tf = self.aggregator.ingest_tick(norm_tick)

        tick_payload = {"type": "tick", **norm_tick.model_dump()}

        async with self._clients_lock:
            targets = [
                (sub.client_id, sub.websocket, sub.timeframe)
                for sub in self._clients.values()
                if sym in sub.symbols
            ]

        if not targets:
            return

        dead_ids: List[str] = []
        for client_id, ws, tf in targets:
            try:
                await ws.send_json(tick_payload)
                bar = bars_by_tf.get(tf) or bars_by_tf.get("1m")
                if bar is not None:
                    await ws.send_json(
                        {
                            "type": "bar",
                            "symbol": sym,
                            "timeframe": bar.timeframe,
                            "bar": bar.model_dump(),
                        }
                    )
            except Exception:
                dead_ids.append(client_id)

        if dead_ids:
            async with self._clients_lock:
                for cid in dead_ids:
                    sub = self._clients.pop(cid, None)
                    if sub is not None:
                        self._ws_to_id.pop(id(sub.websocket), None)

    async def _sim_loop(self) -> None:
        """Emit synthetic random-walk ticks every ~100ms while SIM mode is active."""
        try:
            while self._started and self.sim_mode:
                symbols = self.get_subscribed_symbols()
                if symbols:
                    now = time.time()
                    for sym in symbols:
                        tick = self._next_sim_tick(sym, now)
                        await self.publish_tick(tick)
                await asyncio.sleep(self._sim_interval)
        except asyncio.CancelledError:
            raise

    def _next_sim_tick(self, symbol: str, timestamp: float) -> TickEvent:
        sym = normalize_symbol(symbol)
        base = self._last_prices.get(sym)
        if base is None:
            base = _default_price_for_symbol(sym)

        crypto = is_crypto_symbol(sym)
        drift_pct = self._sim_rng.gauss(0.0, 0.0008 if crypto else 0.0004)
        next_price = max(0.01, base * (1.0 + drift_pct))
        decimals = 2 if next_price >= 10 else 4
        next_price = round(next_price, decimals)
        size = round(self._sim_rng.uniform(0.05, 1.5) if crypto else self._sim_rng.uniform(5.0, 250.0), 4 if crypto else 0)
        self._last_prices[sym] = next_price

        return TickEvent(
            symbol=sym,
            price=next_price,
            size=size,
            timestamp=timestamp,
            asset_class="crypto" if crypto else "equity",
            source="sim",
        )

    def generate_sim_bars(
        self,
        symbol: str,
        timeframe: str = "1D",
        limit: int = 300,
    ) -> List[OHLCVBar]:
        """Generate deterministic synthetic historical OHLCV bars for offline SIM mode."""
        sym = normalize_symbol(symbol)
        try:
            tf = normalize_timeframe(timeframe)
        except ValueError:
            tf = "1D"
        tf_sec = TIMEFRAME_SECONDS[tf]
        crypto = is_crypto_symbol(sym)
        raw_limit = max(1, min(int(limit), 2000))
        if tf == "1M" and raw_limit > 31:
            count = 30 if crypto else 22
        elif tf == "3M" and raw_limit > 95:
            count = 90 if crypto else 65
        elif tf == "6M" and raw_limit > 186:
            count = 180 if crypto else 130
        elif tf == "ALL" and raw_limit > 240:
            count = 240
        else:
            count = min(raw_limit, 1000)

        seed = zlib.crc32(f"{sym}:{tf}".encode("utf-8"))
        rng = random.Random(seed)
        anchor = _default_price_for_symbol(sym)
        if tf == "1W":
            d_utc = dt.datetime.now(dt.timezone.utc)
            now_monday = (d_utc - dt.timedelta(days=d_utc.weekday())).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            now_bucket = int(now_monday.timestamp())
        elif tf == "ALL":
            d_utc = dt.datetime.now(dt.timezone.utc).replace(
                day=1, hour=0, minute=0, second=0, microsecond=0
            )
            now_bucket = int(d_utc.timestamp())
        else:
            now_bucket = int(time.time() // tf_sec) * tf_sec
        start_bucket = now_bucket - (count - 1) * tf_sec

        # Walk backward/forward around anchor so ending price sits near realistic anchor.
        price = anchor * 0.94
        if tf == "ALL":
            vol_scale = 0.045
        elif tf == "1W":
            vol_scale = 0.025
        elif tf in {"1D", "1M", "3M", "6M"}:
            vol_scale = 0.012
        else:
            vol_scale = 0.004
        if crypto:
            vol_scale *= 1.5

        bars: List[OHLCVBar] = []
        for idx in range(count):
            t = start_bucket + idx * tf_sec
            ret = rng.gauss(0.0002, vol_scale)
            open_px = round(price, 2 if price >= 10 else 4)
            close_px = round(max(0.01, open_px * (1.0 + ret)), 2 if open_px >= 10 else 4)
            wick_up = abs(rng.gauss(0.0, vol_scale * 0.6))
            wick_dn = abs(rng.gauss(0.0, vol_scale * 0.6))
            high_px = round(max(open_px, close_px) * (1.0 + wick_up), 2 if open_px >= 10 else 4)
            low_px = round(max(0.01, min(open_px, close_px) * (1.0 - wick_dn)), 2 if open_px >= 10 else 4)
            volume = round(rng.uniform(25.0, 450.0) if crypto else rng.uniform(50_000.0, 1_500_000.0), 2)
            bars.append(
                OHLCVBar(
                    time=t,
                    open=open_px,
                    high=high_px,
                    low=low_px,
                    close=close_px,
                    volume=volume,
                    symbol=sym,
                    timeframe=tf,
                )
            )
            price = close_px

        self._last_prices[sym] = bars[-1].close
        return bars

    async def get_bars(
        self,
        symbol: str,
        timeframe: str = "1D",
        limit: int = 300,
        sim: bool = False,
    ) -> Dict[str, Any]:
        """Fetch historical bars (live Alpaca or synthetic SIM) and stitch with forming bar."""
        sym = normalize_symbol(symbol)
        try:
            tf = normalize_timeframe(timeframe)
        except ValueError:
            tf = "1D"
        warnings: List[str] = []
        bars: List[OHLCVBar] = []
        source = "alpaca"

        use_sim = bool(sim) or self.sim_mode
        if not sim and (self._has_alpaca_keys() or not self._owns_provider):
            result = await self.alpaca_provider.get_bars(sym, timeframe=tf, limit=limit)
            if isinstance(result, tuple):
                bars, provider_warnings = result
                warnings.extend(provider_warnings)
            elif isinstance(result, dict):
                bars = result.get("bars", [])
                warnings.extend(result.get("warnings", []))
            else:
                bars = list(result or [])

        if not bars and use_sim:
            bars = self.generate_sim_bars(sym, timeframe=tf, limit=limit)
            source = "sim"
            if not self._has_alpaca_keys():
                warnings.append("Alpaca API keys not configured; serving synthetic SIM bars.")
        elif not bars and not use_sim:
            if not self._has_alpaca_keys():
                warnings.append("Alpaca API keys not configured and SIM mode is off.")
            source = "none"

        if bars:
            if (
                source == "alpaca"
                and not use_sim
                and not is_crypto_symbol(sym)
                and tf in _YF_VOLUME_PARAMS
                and str(getattr(self.config, "market_feed", "iex")).lower() == "iex"
                and isinstance(self.alpaca_provider, AlpacaMarketProvider)
            ):
                bars, vol_source = self._apply_consolidated_volume(sym, tf, bars)
            else:
                vol_source = source
            self.aggregator.seed_bars(sym, tf, bars)
        else:
            vol_source = source
        stitched = self.aggregator.stitch_bars(sym, tf, bars)
        if len(stitched) > limit:
            stitched = stitched[-limit:]

        return {
            "symbol": sym,
            "timeframe": tf,
            "bars": [b.model_dump() for b in stitched],
            "warnings": warnings,
            "source": source,
            "volume_source": vol_source,
        }

    def _apply_consolidated_volume(
        self,
        symbol: str,
        timeframe: str,
        bars: List[OHLCVBar],
    ) -> Tuple[List[OHLCVBar], str]:
        """Overlay cached consolidated yfinance volumes onto daily+ IEX bars without blocking."""
        cache_key = f"yf:vol:{symbol}:{timeframe}"
        cached = self.cache.get(cache_key)
        if isinstance(cached, dict) and cached:
            if "__empty__" in cached:
                return bars, "alpaca_iex"
            enriched = [
                b.model_copy(
                    update={
                        "volume": max(
                            float(b.volume),
                            float(cached.get(_volume_bucket_key(b.time, timeframe), 0.0)),
                        )
                    }
                )
                for b in bars
            ]
            return enriched, "consolidated_yfinance"

        # Warm the consolidated volume cache asynchronously so current bar render stays zero-wait.
        self._schedule_volume_warm(symbol, timeframe, cache_key)
        return bars, "alpaca_iex"

    def _schedule_volume_warm(self, symbol: str, timeframe: str, cache_key: str) -> None:
        """Launch at most one deduplicated background yfinance volume fetch per (symbol, tf)."""
        task_key = (symbol, timeframe)
        existing = self._vol_tasks.get(task_key)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _warm() -> None:
            try:
                vols: Dict[str, float] = {}
                if self.massive_provider is not None and getattr(self.config, "has_massive_key", False):
                    try:
                        vols = await self.massive_provider.get_consolidated_volumes(symbol, timeframe=timeframe)
                    except Exception as exc:
                        logger.debug("Massive consolidated volume fetch failed for %s (%s): %s", symbol, timeframe, exc)
                if not vols:
                    vols = await asyncio.to_thread(_fetch_yf_consolidated_volumes, symbol, timeframe)
                ttl = 300 if timeframe == "1D" else 3600
                self.cache.set(cache_key, vols if vols else {"__empty__": 0.0}, ttl_seconds=ttl if vols else 120)
            except Exception as exc:
                logger.debug("Background consolidated volume warm failed for %s (%s): %s", symbol, timeframe, exc)
            finally:
                self._vol_tasks.pop(task_key, None)

        self._vol_tasks[task_key] = loop.create_task(_warm(), name=f"yf-vol-{symbol}-{timeframe}")

    def status(self) -> Dict[str, Any]:
        """Return current MarketHub health and subscription metadata."""
        stream_connected = bool(getattr(self.stream_client, "is_connected", False))
        return {
            "feed": getattr(self.config, "market_feed", "iex"),
            "sim_mode": self.sim_mode,
            "connected_clients": len(self._clients),
            "subscribed_symbols": self.get_subscribed_symbols(),
            "upstream_connected": stream_connected or self._upstream_connected,
        }
