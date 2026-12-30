"""Massive (api.massive.com) consolidated market bars, dividends, and news provider."""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any, Dict, List, Optional, Tuple

import httpx

from terminal.cache import AsyncTokenBucket, SQLiteTTLCache
from terminal.config import TerminalConfig, get_config
from terminal.providers.alpaca_feed import is_crypto_symbol, normalize_symbol, normalize_timeframe
from terminal.providers.base import NewsItem, OHLCVBar

logger = logging.getLogger(__name__)

# (multiplier, timespan, lookback_days)
MASSIVE_TIMEFRAME_SPECS: Dict[str, Tuple[int, str, int]] = {
    "1D": (1, "day", 730),
    "1W": (1, "week", 1825),
    "1M": (1, "day", 95),
    "3M": (1, "day", 185),
    "6M": (1, "day", 365),
    "ALL": (1, "month", 3650),
}


def _to_massive_wire_symbol(symbol: str) -> str:
    norm = normalize_symbol(symbol)
    return norm.replace(".", "-")


def _volume_key_from_epoch(epoch_sec: int, timeframe: str) -> str:
    d = dt.datetime.fromtimestamp(int(epoch_sec), tz=dt.timezone.utc).date()
    if timeframe == "ALL":
        return f"{d.year:04d}-{d.month:02d}"
    if timeframe == "1W":
        iso = d.isocalendar()
        return f"{iso[0]:04d}-W{iso[1]:02d}"
    return f"{d.year:04d}-{d.month:02d}-{d.day:02d}"


class MassiveProvider:
    """Rate-limited and SQLite-cached Massive REST provider for consolidated market data."""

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
            self.config.massive_rpm,
            self.config.massive_burst,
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

    async def _get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not self.config.has_massive_key:
            return {}
        await self.rate_limiter.acquire()
        client = self._get_client()
        url = f"{self.config.massive_base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self.config.massive_api_key}",
            "Accept": "application/json",
        }
        resp = await client.get(url, params=params or {}, headers=headers)
        if resp.status_code in (401, 403):
            raise PermissionError(f"Massive HTTP {resp.status_code}: {resp.text[:160]}")
        resp.raise_for_status()
        payload = resp.json()
        return payload if isinstance(payload, dict) else {}

    async def get_bars(
        self,
        symbol: str,
        timeframe: str = "1D",
        limit: int = 300,
    ) -> Dict[str, Any]:
        """Fetch consolidated historical equity OHLCV bars for daily+ timeframes."""
        sym = normalize_symbol(symbol)
        tf = normalize_timeframe(timeframe)
        if not sym or is_crypto_symbol(sym):
            return {"symbol": sym, "timeframe": tf, "bars": [], "warnings": [], "source": "massive"}
        if not self.config.has_massive_key:
            return {
                "symbol": sym,
                "timeframe": tf,
                "bars": [],
                "warnings": ["Massive API key not configured (MASSIVE_API_KEY)"],
                "source": "massive",
            }
        spec = MASSIVE_TIMEFRAME_SPECS.get(tf)
        if spec is None:
            return {"symbol": sym, "timeframe": tf, "bars": [], "warnings": [], "source": "massive"}

        safe_limit = max(1, min(int(limit), 5000))
        cache_key = f"massive:bars:{sym}:{tf}:{safe_limit}"
        cached = self.cache.get(cache_key)
        if isinstance(cached, dict):
            return {
                "symbol": sym,
                "timeframe": tf,
                "bars": [OHLCVBar(**b) for b in cached.get("bars", [])],
                "warnings": list(cached.get("warnings", [])),
                "source": "massive",
            }

        mult, timespan, lookback_days = spec
        end_date = dt.datetime.now(dt.timezone.utc).date()
        start_date = end_date - dt.timedelta(days=lookback_days)
        wire_sym = _to_massive_wire_symbol(sym)
        path = f"/v2/aggs/ticker/{wire_sym}/range/{mult}/{timespan}/{start_date.isoformat()}/{end_date.isoformat()}"
        warnings: List[str] = []
        bars: List[OHLCVBar] = []

        try:
            payload = await self._get_json(
                path,
                params={"adjusted": "true", "sort": "asc", "limit": safe_limit},
            )
            for row in payload.get("results") or []:
                if not isinstance(row, dict) or row.get("t") is None:
                    continue
                bars.append(
                    OHLCVBar(
                        time=int(float(row["t"]) // 1000),
                        open=float(row.get("o", 0.0)),
                        high=float(row.get("h", 0.0)),
                        low=float(row.get("l", 0.0)),
                        close=float(row.get("c", 0.0)),
                        volume=float(row.get("v", 0.0)),
                        symbol=sym,
                        timeframe=tf,
                    )
                )
            if len(bars) > safe_limit:
                bars = bars[-safe_limit:]
            ttl = self.config.massive_ttl if tf == "1D" else max(3600, self.config.massive_ttl)
            self.cache.set(
                cache_key,
                {"bars": [b.model_dump() for b in bars], "warnings": warnings},
                ttl_seconds=ttl if bars else 120,
            )
        except Exception as exc:
            logger.debug("Massive get_bars failed for %s (%s): %s", sym, tf, exc)
            warnings.append(f"Massive bars unavailable: {exc}")

        return {"symbol": sym, "timeframe": tf, "bars": bars, "warnings": warnings, "source": "massive"}

    async def get_consolidated_volumes(
        self,
        symbol: str,
        timeframe: str = "1D",
        limit: int = 500,
    ) -> Dict[str, float]:
        """Return date-bucketed consolidated trading volumes for overlaying onto IEX bars."""
        res = await self.get_bars(symbol, timeframe=timeframe, limit=limit)
        vol_map: Dict[str, float] = {}
        for bar in res.get("bars") or []:
            if bar.volume > 0.0:
                k = _volume_key_from_epoch(bar.time, normalize_timeframe(timeframe))
                vol_map[k] = max(vol_map.get(k, 0.0), float(bar.volume))
        return vol_map

    async def get_news(self, symbol: str, limit: int = 20) -> Dict[str, Any]:
        """Fetch recent structured ticker news from Massive `/v2/reference/news`."""
        sym = normalize_symbol(symbol)
        if not sym or is_crypto_symbol(sym) or not self.config.has_massive_key:
            return {"symbol": sym, "items": [], "warnings": [], "enabled": self.config.has_massive_key, "source": "massive"}

        safe_limit = max(1, min(int(limit), 50))
        cache_key = f"massive:news:{sym}:{safe_limit}"
        cached = self.cache.get(cache_key)
        if isinstance(cached, dict):
            return {
                "symbol": sym,
                "items": [NewsItem(**it) for it in cached.get("items", [])],
                "warnings": list(cached.get("warnings", [])),
                "enabled": True,
                "source": "massive",
            }

        items: List[NewsItem] = []
        warnings: List[str] = []
        try:
            payload = await self._get_json(
                "/v2/reference/news",
                params={"ticker": _to_massive_wire_symbol(sym), "limit": safe_limit, "sort": "published_utc", "order": "desc"},
            )
            for idx, row in enumerate(payload.get("results") or []):
                if not isinstance(row, dict) or not row.get("title"):
                    continue
                pub = row.get("publisher") or {}
                pub_name = pub.get("name") if isinstance(pub, dict) else ""
                items.append(
                    NewsItem(
                        id=str(row.get("id") or f"massive-{sym}-{idx}"),
                        headline=str(row["title"]).strip(),
                        summary=str(row.get("description") or "")[:400],
                        source=f"Massive ({pub_name})" if pub_name else "Massive",
                        url=str(row.get("article_url") or ""),
                        published_at=str(row.get("published_utc") or ""),
                        symbols=[str(t) for t in (row.get("tickers") or [sym])][:10],
                    )
                )
            self.cache.set(
                cache_key,
                {"items": [it.model_dump() for it in items], "warnings": warnings},
                ttl_seconds=self.config.news_ttl,
            )
        except Exception as exc:
            logger.debug("Massive get_news failed for %s: %s", sym, exc)
            warnings.append(f"Massive news unavailable: {exc}")

        return {"symbol": sym, "items": items, "warnings": warnings, "enabled": True, "source": "massive"}

    async def get_dividends(self, symbol: str, limit: int = 12) -> Dict[str, Any]:
        """Fetch historical corporate dividend distributions from Massive `/v3/reference/dividends`."""
        sym = normalize_symbol(symbol)
        if not sym or is_crypto_symbol(sym):
            return {"symbol": sym, "dividends": [], "warnings": [], "enabled": self.config.has_massive_key, "source": "massive"}
        if not self.config.has_massive_key:
            return {
                "symbol": sym,
                "dividends": [],
                "warnings": ["Massive API key not configured (MASSIVE_API_KEY)"],
                "enabled": False,
                "source": "massive",
            }

        safe_limit = max(1, min(int(limit), 100))
        cache_key = f"massive:dividends:{sym}:{safe_limit}"
        cached = self.cache.get(cache_key)
        if isinstance(cached, dict):
            return cached

        dividends: List[Dict[str, Any]] = []
        warnings: List[str] = []
        try:
            payload = await self._get_json(
                "/v3/reference/dividends",
                params={"ticker": _to_massive_wire_symbol(sym), "limit": safe_limit},
            )
            dividends = [row for row in (payload.get("results") or []) if isinstance(row, dict)]
            out = {
                "symbol": sym,
                "dividends": dividends,
                "warnings": warnings,
                "enabled": True,
                "source": "massive",
            }
            self.cache.set(cache_key, out, ttl_seconds=3600)
            return out
        except Exception as exc:
            logger.debug("Massive get_dividends failed for %s: %s", sym, exc)
            warnings.append(f"Massive dividends unavailable: {exc}")
            return {"symbol": sym, "dividends": [], "warnings": warnings, "enabled": True, "source": "massive"}
