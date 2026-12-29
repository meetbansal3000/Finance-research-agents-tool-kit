"""Alpaca Market Data v2/v1beta3 REST & WebSocket streaming providers."""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
import logging
import random
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

import httpx
import websockets

from terminal.cache import AsyncTokenBucket, SQLiteTTLCache
from terminal.config import TerminalConfig, get_config
from terminal.providers.base import (
    MarketDataProvider,
    NewsItem,
    NewsProvider,
    OHLCVBar,
    TickEvent,
)

logger = logging.getLogger(__name__)

ALPACA_TIMEFRAMES: Dict[str, str] = {
    "1m": "1Min",
    "5m": "5Min",
    "15m": "15Min",
    "1h": "1Hour",
    "1D": "1Day",
    "1W": "1Week",
    "1M": "1Day",
    "3M": "1Day",
    "6M": "1Day",
    "ALL": "1Month",
}

_TIMEFRAME_ALIASES: Dict[str, str] = {
    "1m": "1m",
    "1min": "1m",
    "5m": "5m",
    "5min": "5m",
    "15m": "15m",
    "15min": "15m",
    "1h": "1h",
    "1hour": "1h",
    "1d": "1D",
    "1day": "1D",
    "d": "1D",
    "1w": "1W",
    "1wk": "1W",
    "1week": "1W",
    "w": "1W",
    "1mo": "1M",
    "1month": "1M",
    "3m": "3M",
    "3mo": "3M",
    "3month": "3M",
    "6m": "6M",
    "6mo": "6M",
    "6month": "6M",
    "all": "ALL",
    "max": "ALL",
}

_CRYPTO_SYMBOLS = {"BTCUSD", "ETHUSD", "SOLUSD", "DOGEUSD", "AVAXUSD", "LINKUSD", "LTCUSD", "BCHUSD", "UNIUSD"}


def normalize_timeframe(timeframe: str) -> str:
    tf = (timeframe or "1D").strip()
    if tf in ALPACA_TIMEFRAMES:
        return tf
    mapped = _TIMEFRAME_ALIASES.get(tf.lower())
    if mapped:
        return mapped
    raise ValueError(f"Unsupported timeframe '{timeframe}'. Supported: {list(ALPACA_TIMEFRAMES.keys())}")


def is_crypto_symbol(symbol: str) -> bool:
    s = (symbol or "").strip().upper()
    if "/" in s:
        return True
    if s.endswith("-USD") or s.endswith("-USDT") or s.endswith("-USDC"):
        return True
    return s in _CRYPTO_SYMBOLS


def normalize_symbol(symbol: str) -> str:
    s = (symbol or "").strip().upper()
    if not s:
        return s
    if "/" in s:
        return s
    for suffix in ("-USD", "-USDT", "-USDC"):
        if s.endswith(suffix):
            base = s[: -len(suffix)]
            quote = suffix[1:]
            return f"{base}/{quote}"
    if s in _CRYPTO_SYMBOLS:
        return f"{s[:-3]}/USD"
    return s


def _to_alpaca_wire_equity(symbol: str) -> str:
    s = symbol.strip().upper()
    if s == "BRK":
        return "BRK.B"
    if "-" in s and len(s) <= 7:
        base, suffix = s.split("-", 1)
        if 1 <= len(base) <= 5 and len(suffix) == 1 and base.isalpha() and suffix.isalpha():
            return f"{base}.{suffix}"
    return s


def _parse_timestamp_seconds(value: Any) -> int:
    if isinstance(value, (int, float)):
        # Handle nanoseconds/milliseconds vs seconds defensively
        num = float(value)
        if num > 1e15:
            return int(num / 1e9)
        if num > 1e12:
            return int(num / 1e3)
        return int(num)
    text = str(value or "").strip()
    if not text:
        return 0
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return int(parsed.timestamp())


def _parse_timestamp_float(value: Any) -> float:
    if isinstance(value, (int, float)):
        num = float(value)
        if num > 1e15:
            return num / 1e9
        if num > 1e12:
            return num / 1e3
        return num
    text = str(value or "").strip()
    if not text:
        return dt.datetime.now(dt.timezone.utc).timestamp()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return dt.datetime.now(dt.timezone.utc).timestamp()


def _compute_lookback_start(tf: str, limit: int) -> str:
    now = dt.datetime.now(dt.timezone.utc)
    if tf == "ALL":
        days = 365 * 20
    elif tf == "1W":
        days = max(365, int(limit * 7) + 14)
    elif tf == "6M":
        days = 186
    elif tf == "3M":
        days = 95
    elif tf == "1M":
        days = 32
    elif tf == "1D":
        days = max(14, int(limit * 1.7) + 7)
    elif tf == "1h":
        days = max(7, int(limit / 6) + 5)
    elif tf == "15m":
        days = max(5, int(limit / 24) + 4)
    elif tf == "5m":
        days = max(4, int(limit / 72) + 3)
    else:  # 1m
        days = max(3, int(limit / 360) + 3)
    start_dt = now - dt.timedelta(days=days)
    return start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class AlpacaMarketProvider(MarketDataProvider, NewsProvider):
    """Async REST provider for Alpaca US Equities (IEX/SIP), Crypto bars, and News."""

    def __init__(
        self,
        config: Optional[TerminalConfig] = None,
        cache: Optional[SQLiteTTLCache] = None,
        rate_limiter: Optional[AsyncTokenBucket] = None,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.config = config or get_config()
        self.cache = cache or SQLiteTTLCache(self.config.cache_db)
        self.rate_limiter = rate_limiter or AsyncTokenBucket(
            self.config.alpaca_rpm,
            self.config.alpaca_burst,
        )
        self._external_client = client
        self._owned_client: Optional[httpx.AsyncClient] = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None or self._owned_client.is_closed:
            self._owned_client = httpx.AsyncClient(timeout=15.0)
        return self._owned_client

    async def aclose(self) -> None:
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()

    def _auth_headers(self) -> Dict[str, str]:
        return {
            "APCA-API-KEY-ID": self.config.alpaca_api_key,
            "APCA-API-SECRET-KEY": self.config.alpaca_secret_key,
        }

    async def get_bars(
        self,
        symbol: str,
        timeframe: str = "1D",
        limit: int = 300,
    ) -> Dict[str, Any]:
        norm_sym = normalize_symbol(symbol)
        tf = normalize_timeframe(timeframe)
        limit = max(1, min(int(limit), 10000))
        warnings: List[str] = []

        if not norm_sym:
            return {
                "symbol": "",
                "timeframe": tf,
                "bars": [],
                "warnings": ["Symbol must not be empty"],
                "source": "alpaca",
            }

        if not self.config.has_alpaca_keys:
            return {
                "symbol": norm_sym,
                "timeframe": tf,
                "bars": [],
                "warnings": ["Alpaca API keys not configured (ALPACA_API_KEY / APCA_API_KEY_ID)"],
                "source": "alpaca",
            }

        cache_key = f"alpaca:bars:{norm_sym}:{tf}:{limit}:{self.config.market_feed}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            bars = [OHLCVBar(**b) for b in cached.get("bars", [])]
            return {
                "symbol": norm_sym,
                "timeframe": tf,
                "bars": bars,
                "warnings": list(cached.get("warnings", [])),
                "source": "alpaca",
            }

        alpaca_tf = ALPACA_TIMEFRAMES[tf]
        start_iso = _compute_lookback_start(tf, limit)
        is_crypto = is_crypto_symbol(norm_sym)
        max_pages = 20

        client = self._get_client()

        try:
            if is_crypto:
                url = f"{self.config.alpaca_data_base_url}/v1beta3/crypto/us/bars"
                base_params: Dict[str, Any] = {
                    "symbols": norm_sym,
                    "timeframe": alpaca_tf,
                    "start": start_iso,
                    "sort": "desc",
                }
            else:
                wire_sym = _to_alpaca_wire_equity(norm_sym)
                url = f"{self.config.alpaca_data_base_url}/v2/stocks/{wire_sym}/bars"
                base_params = {
                    "timeframe": alpaca_tf,
                    "feed": self.config.market_feed,
                    "adjustment": "all",
                    "start": start_iso,
                    "sort": "desc",
                }

            bars: List[OHLCVBar] = []
            page_token: Optional[str] = None
            seen_tokens: Set[str] = set()
            http_error = False

            for _ in range(max_pages):
                await self.rate_limiter.acquire()
                remaining = max(1, limit - len(bars))
                params = dict(base_params)
                params["limit"] = remaining
                if page_token:
                    params["page_token"] = page_token

                resp = await client.get(url, headers=self._auth_headers(), params=params)
                if resp.status_code >= 400:
                    warnings.append(f"Alpaca bars HTTP {resp.status_code} for {norm_sym}: {resp.text[:200]}")
                    http_error = True
                    break

                payload = resp.json()
                if is_crypto:
                    raw_bars = payload.get("bars", {}).get(norm_sym, []) or []
                else:
                    raw_bars = payload.get("bars", []) or []

                for row in raw_bars:
                    ts = _parse_timestamp_seconds(row.get("t"))
                    if ts <= 0:
                        continue
                    bars.append(
                        OHLCVBar(
                            time=ts,
                            open=float(row.get("o", 0.0)),
                            high=float(row.get("h", 0.0)),
                            low=float(row.get("l", 0.0)),
                            close=float(row.get("c", 0.0)),
                            volume=float(row.get("v", 0.0)),
                            symbol=norm_sym,
                            timeframe=tf,
                        )
                    )

                next_token = payload.get("next_page_token")
                if not next_token or len(bars) >= limit:
                    break
                token_str = str(next_token)
                if token_str in seen_tokens:
                    break
                seen_tokens.add(token_str)
                page_token = token_str

            if http_error and not bars:
                return {
                    "symbol": norm_sym,
                    "timeframe": tf,
                    "bars": [],
                    "warnings": warnings,
                    "source": "alpaca",
                }

            bars.sort(key=lambda b: b.time)
            if len(bars) > limit:
                bars = bars[-limit:]

            if not http_error:
                ttl = 300 if tf in {"1W", "ALL"} else (60 if tf in {"1D", "1M", "3M", "6M"} else 15)
                self.cache.set(
                    cache_key,
                    {"bars": [b.model_dump() for b in bars], "warnings": warnings},
                    ttl_seconds=ttl,
                )
            return {
                "symbol": norm_sym,
                "timeframe": tf,
                "bars": bars,
                "warnings": warnings,
                "source": "alpaca",
            }
        except httpx.HTTPError as exc:
            warnings.append(f"Alpaca bars request error for {norm_sym}: {exc}")
        except Exception as exc:
            warnings.append(f"Alpaca bars unexpected error for {norm_sym}: {exc}")

        return {
            "symbol": norm_sym,
            "timeframe": tf,
            "bars": [],
            "warnings": warnings,
            "source": "alpaca",
        }

    async def get_news(
        self,
        symbol: str,
        limit: int = 20,
    ) -> Dict[str, Any]:
        norm_sym = normalize_symbol(symbol)
        limit = max(1, min(int(limit), 50))
        warnings: List[str] = []

        if not self.config.has_alpaca_keys:
            return {
                "symbol": norm_sym,
                "items": [],
                "warnings": ["Alpaca API keys not configured (ALPACA_API_KEY / APCA_API_KEY_ID)"],
                "enabled": False,
                "source": "alpaca",
            }

        cache_key = f"alpaca:news:{norm_sym}:{limit}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            items = [NewsItem(**item) for item in cached.get("items", [])]
            return {
                "symbol": norm_sym,
                "items": items,
                "warnings": list(cached.get("warnings", [])),
                "enabled": True,
                "source": "alpaca",
            }

        query_sym = norm_sym.replace("/", "") if is_crypto_symbol(norm_sym) else _to_alpaca_wire_equity(norm_sym)
        await self.rate_limiter.acquire()
        client = self._get_client()

        try:
            url = f"{self.config.alpaca_data_base_url}/v1beta1/news"
            params = {"symbols": query_sym, "limit": limit, "sort": "desc"}
            resp = await client.get(url, headers=self._auth_headers(), params=params)
            if resp.status_code >= 400:
                warnings.append(f"Alpaca news HTTP {resp.status_code} for {norm_sym}: {resp.text[:200]}")
                return {
                    "symbol": norm_sym,
                    "items": [],
                    "warnings": warnings,
                    "enabled": True,
                    "source": "alpaca",
                }

            payload = resp.json()
            items: List[NewsItem] = []
            for row in payload.get("news", []) or []:
                items.append(
                    NewsItem(
                        id=str(row.get("id", "")),
                        headline=str(row.get("headline", "")),
                        summary=str(row.get("summary", "") or ""),
                        source=str(row.get("source", "alpaca") or "alpaca"),
                        url=str(row.get("url", "") or ""),
                        published_at=str(row.get("created_at") or row.get("updated_at") or ""),
                        symbols=[str(s) for s in (row.get("symbols") or [])],
                    )
                )

            self.cache.set(
                cache_key,
                {"items": [it.model_dump() for it in items], "warnings": warnings},
                ttl_seconds=self.config.news_ttl,
            )
            return {
                "symbol": norm_sym,
                "items": items,
                "warnings": warnings,
                "enabled": True,
                "source": "alpaca",
            }
        except httpx.HTTPError as exc:
            warnings.append(f"Alpaca news request error for {norm_sym}: {exc}")
        except Exception as exc:
            warnings.append(f"Alpaca news unexpected error for {norm_sym}: {exc}")

        return {
            "symbol": norm_sym,
            "items": [],
            "warnings": warnings,
            "enabled": True,
            "source": "alpaca",
        }


class AlpacaStreamClient:
    """Async WebSocket streamer for Alpaca US equities (/v2/{feed}) and crypto (/v1beta3/crypto/us)."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        feed: Optional[str] = None,
        on_tick: Optional[Callable[[TickEvent], Any]] = None,
        equity_url: Optional[str] = None,
        crypto_url: Optional[str] = None,
        config: Optional[TerminalConfig] = None,
        max_quote_spread_pct: float = 0.025,
    ) -> None:
        cfg = config or get_config()
        self.api_key = (api_key if api_key is not None else cfg.alpaca_api_key).strip()
        self.secret_key = (secret_key if secret_key is not None else cfg.alpaca_secret_key).strip()
        self.feed = (feed or cfg.market_feed or "iex").strip().lower()
        self.on_tick = on_tick
        self.max_quote_spread_pct = float(max_quote_spread_pct)

        base_ws = cfg.alpaca_stream_base_url.rstrip("/")
        self.equity_url = equity_url or f"{base_ws}/v2/{self.feed}"
        self.crypto_url = crypto_url or f"{base_ws}/v1beta3/crypto/us"

        self._equity_symbols: Set[str] = set()
        self._crypto_symbols: Set[str] = set()
        self._running = False
        self._equity_task: Optional[asyncio.Task[None]] = None
        self._crypto_task: Optional[asyncio.Task[None]] = None
        self._equity_ws: Any = None
        self._crypto_ws: Any = None
        self._equity_connected = False
        self._crypto_connected = False
        self._last_error: Optional[str] = None

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.secret_key)

    @property
    def is_connected(self) -> bool:
        return self._equity_connected or self._crypto_connected

    def status(self) -> Dict[str, Any]:
        return {
            "configured": self.is_configured,
            "running": self._running,
            "equity_connected": self._equity_connected,
            "crypto_connected": self._crypto_connected,
            "equity_symbols": sorted(self._equity_symbols),
            "crypto_symbols": sorted(self._crypto_symbols),
            "last_error": self._last_error,
        }

    def parse_messages(self, raw_payload: str, asset_class: str = "equity") -> List[TickEvent]:
        """Parse Alpaca WebSocket JSON message list into normalized TickEvent objects."""
        try:
            events = json.loads(raw_payload)
        except Exception:
            return []

        if not isinstance(events, list):
            events = [events]

        ticks: List[TickEvent] = []
        for ev in events:
            if not isinstance(ev, dict):
                continue
            msg_type = ev.get("T")
            sym = normalize_symbol(str(ev.get("S", "")))
            if not sym:
                continue

            if msg_type == "t":
                price = float(ev.get("p") or 0.0)
                size = float(ev.get("s") or 0.0)
                ts = _parse_timestamp_float(ev.get("t"))
                if price > 0:
                    ticks.append(
                        TickEvent(
                            symbol=sym,
                            price=price,
                            size=size,
                            timestamp=ts,
                            asset_class=asset_class,
                            source="alpaca",
                        )
                    )
            elif msg_type == "q":
                bp = float(ev.get("bp") or 0.0)
                ap = float(ev.get("ap") or 0.0)
                if bp > 0 and ap > 0 and ap >= bp:
                    mid = (bp + ap) / 2.0
                    spread_pct = (ap - bp) / mid if mid > 0 else 1.0
                    if spread_pct <= self.max_quote_spread_pct:
                        ts = _parse_timestamp_float(ev.get("t"))
                        ticks.append(
                            TickEvent(
                                symbol=sym,
                                price=mid,
                                size=0.0,
                                timestamp=ts,
                                asset_class=asset_class,
                                source="alpaca",
                            )
                        )
        return ticks

    async def _emit_tick(self, tick: TickEvent) -> None:
        if self.on_tick is None:
            return
        res = self.on_tick(tick)
        if inspect.isawaitable(res):
            await res

    async def start(self) -> None:
        if self._running:
            return
        if not self.is_configured:
            self._last_error = "Alpaca API keys not configured"
            logger.info("AlpacaStreamClient not started: API keys missing.")
            return
        self._running = True
        if self._equity_symbols and (self._equity_task is None or self._equity_task.done()):
            self._equity_task = asyncio.create_task(self._run_stream("equity", self.equity_url))
        if self._crypto_symbols and (self._crypto_task is None or self._crypto_task.done()):
            self._crypto_task = asyncio.create_task(self._run_stream("crypto", self.crypto_url))

    async def stop(self) -> None:
        self._running = False
        tasks = [t for t in (self._equity_task, self._crypto_task) if t is not None and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._equity_task = None
        self._crypto_task = None
        self._equity_connected = False
        self._crypto_connected = False

    async def subscribe(self, symbols: Iterable[str]) -> None:
        added_eq: List[str] = []
        added_cr: List[str] = []
        for raw in symbols:
            norm = normalize_symbol(raw)
            if not norm:
                continue
            if is_crypto_symbol(norm):
                if norm not in self._crypto_symbols:
                    self._crypto_symbols.add(norm)
                    added_cr.append(norm)
            else:
                wire = _to_alpaca_wire_equity(norm)
                if wire not in self._equity_symbols:
                    self._equity_symbols.add(wire)
                    added_eq.append(wire)

        if self._running and self.is_configured:
            if self._equity_symbols and (self._equity_task is None or self._equity_task.done()):
                self._equity_task = asyncio.create_task(self._run_stream("equity", self.equity_url))
            elif added_eq and self._equity_ws is not None:
                await self._send_sub(self._equity_ws, "subscribe", added_eq)

            if self._crypto_symbols and (self._crypto_task is None or self._crypto_task.done()):
                self._crypto_task = asyncio.create_task(self._run_stream("crypto", self.crypto_url))
            elif added_cr and self._crypto_ws is not None:
                await self._send_sub(self._crypto_ws, "subscribe", added_cr)

    async def unsubscribe(self, symbols: Iterable[str]) -> None:
        rem_eq: List[str] = []
        rem_cr: List[str] = []
        for raw in symbols:
            norm = normalize_symbol(raw)
            if not norm:
                continue
            if is_crypto_symbol(norm):
                if norm in self._crypto_symbols:
                    self._crypto_symbols.discard(norm)
                    rem_cr.append(norm)
            else:
                wire = _to_alpaca_wire_equity(norm)
                if wire in self._equity_symbols:
                    self._equity_symbols.discard(wire)
                    rem_eq.append(wire)

        if rem_eq and self._equity_ws is not None:
            await self._send_sub(self._equity_ws, "unsubscribe", rem_eq)
        if rem_cr and self._crypto_ws is not None:
            await self._send_sub(self._crypto_ws, "unsubscribe", rem_cr)

    async def _send_sub(self, ws: Any, action: str, symbols: List[str]) -> None:
        if not symbols:
            return
        try:
            await ws.send(json.dumps({"action": action, "trades": symbols, "quotes": symbols}))
        except Exception as exc:
            self._last_error = f"WS {action} error: {exc}"

    async def _run_stream(self, asset_class: str, url: str) -> None:
        attempt = 0
        while self._running:
            symbols = sorted(self._crypto_symbols if asset_class == "crypto" else self._equity_symbols)
            if not symbols:
                await asyncio.sleep(0.5)
                continue

            try:
                async with websockets.connect(url, ping_interval=20, ping_timeout=20) as ws:
                    if asset_class == "crypto":
                        self._crypto_ws = ws
                    else:
                        self._equity_ws = ws

                    # Read initial welcome frame
                    await asyncio.wait_for(ws.recv(), timeout=10.0)
                    await ws.send(
                        json.dumps({"action": "auth", "key": self.api_key, "secret": self.secret_key})
                    )
                    auth_raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
                    auth_msgs = json.loads(auth_raw)
                    if isinstance(auth_msgs, list) and any(
                        m.get("T") == "error" for m in auth_msgs if isinstance(m, dict)
                    ):
                        raise RuntimeError(f"Alpaca WS auth failed: {auth_raw}")

                    if asset_class == "crypto":
                        self._crypto_connected = True
                    else:
                        self._equity_connected = True
                    attempt = 0

                    current_syms = sorted(
                        self._crypto_symbols if asset_class == "crypto" else self._equity_symbols
                    )
                    await self._send_sub(ws, "subscribe", current_syms)

                    async for message in ws:
                        if not self._running:
                            break
                        for tick in self.parse_messages(str(message), asset_class=asset_class):
                            await self._emit_tick(tick)

            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._last_error = f"{asset_class} stream error: {exc}"
                logger.warning("AlpacaStreamClient %s disconnected: %s", asset_class, exc)
            finally:
                if asset_class == "crypto":
                    self._crypto_connected = False
                    self._crypto_ws = None
                else:
                    self._equity_connected = False
                    self._equity_ws = None

            if not self._running:
                break
            backoff = min(60.0, float(2 ** min(attempt, 6))) + random.uniform(0.0, 0.5)
            attempt += 1
            await asyncio.sleep(backoff)
