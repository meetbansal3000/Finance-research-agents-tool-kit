"""
terminal/providers/polymarket_provider.py - Read-Only Polymarket Prediction-Market Provider.

Queries Polymarket's public Gamma API (`https://gamma-api.polymarket.com/public-search`)
with zero API key required. Advisory catalyst context only — never overrides quantitative
valuation or risk-veto gates.
"""

from __future__ import annotations

import datetime
import json
import math
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from tools.ledger import ProvenanceLedger
from tools.turn_scope import once_per_turn

GAMMA_PUBLIC_SEARCH_URL = "https://gamma-api.polymarket.com/public-search"
SOURCE_TAG = "POLYMARKET_PUBLIC"

HttpGetJson = Callable[[str, float], Dict[str, Any]]


def _default_http_get_json(url: str, timeout_s: float) -> Dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "MeridianResearchWorkstation/1.0 (read-only)",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _parse_json_str_list(raw: Any) -> Optional[List[str]]:
    if isinstance(raw, list) and all(isinstance(x, str) and x.strip() for x in raw):
        return [x.strip() for x in raw]
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except Exception:
            return None
        if isinstance(parsed, list) and all(isinstance(x, str) and x.strip() for x in parsed):
            return [x.strip() for x in parsed]
    return None


def _safe_float(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return val


class PolymarketProvider:
    """Read-only Polymarket Gamma API client with TTL cache, TurnScope dedup, and provenance."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 300.0,
        timeout_s: float = 8.0,
        sqlite_cache: Optional[Any] = None,
        http_get_json: Optional[HttpGetJson] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.ttl_seconds = float(ttl_seconds)
        self.timeout_s = float(timeout_s)
        self.sqlite_cache = sqlite_cache
        self._http_get_json = http_get_json or _default_http_get_json
        self._clock = clock
        self._lock = threading.Lock()
        self._mem_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    def _cache_get(self, key: str) -> Optional[Dict[str, Any]]:
        now = self._clock()
        with self._lock:
            entry = self._mem_cache.get(key)
            if entry is not None:
                expires_at, payload = entry
                if now < expires_at:
                    return dict(payload)
                self._mem_cache.pop(key, None)
        if self.sqlite_cache is not None:
            try:
                cached = self.sqlite_cache.get(key)
                if isinstance(cached, dict):
                    return cached
            except Exception:
                pass
        return None

    def _cache_set(self, key: str, payload: Dict[str, Any]) -> None:
        expires_at = self._clock() + self.ttl_seconds
        with self._lock:
            self._mem_cache[key] = (expires_at, dict(payload))
        if self.sqlite_cache is not None:
            try:
                self.sqlite_cache.set(key, payload, ttl_seconds=self.ttl_seconds)
            except Exception:
                pass

    def _parse_markets(
        self,
        body: Dict[str, Any],
        *,
        min_liquidity: float,
        max_markets: int,
        now_utc: datetime.datetime,
    ) -> Tuple[List[Dict[str, Any]], int]:
        markets: List[Dict[str, Any]] = []
        dropped = 0
        events = body.get("events") if isinstance(body, dict) else None
        if not isinstance(events, list):
            return markets, 1

        for event in events:
            if not isinstance(event, dict):
                continue
            raw_markets = event.get("markets")
            if not isinstance(raw_markets, list):
                continue
            for raw in raw_markets:
                if not isinstance(raw, dict):
                    dropped += 1
                    continue
                question = str(raw.get("question") or "").strip()
                outcomes = _parse_json_str_list(raw.get("outcomes"))
                price_strs = _parse_json_str_list(raw.get("outcomePrices"))
                if not question or not outcomes or not price_strs or len(outcomes) != len(price_strs):
                    dropped += 1
                    continue
                prices = [_safe_float(p) for p in price_strs]
                if any(p is None or p < 0.0 or p > 1.0 for p in prices):
                    dropped += 1
                    continue

                if raw.get("closed") is True or raw.get("archived") is True or raw.get("active") is False:
                    continue

                end_raw = str(raw.get("endDate") or "").strip()
                if end_raw:
                    try:
                        end_dt = datetime.datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
                        if end_dt.tzinfo is None:
                            end_dt = end_dt.replace(tzinfo=datetime.timezone.utc)
                        if end_dt <= now_utc:
                            continue
                    except ValueError:
                        dropped += 1
                        continue

                liquidity = _safe_float(raw.get("liquidityNum"))
                if liquidity is None:
                    liquidity = _safe_float(raw.get("liquidity")) or 0.0
                if liquidity < min_liquidity:
                    continue

                volume = _safe_float(raw.get("volumeNum"))
                if volume is None:
                    volume = _safe_float(raw.get("volume")) or 0.0

                yes_idx = next((i for i, o in enumerate(outcomes) if o.lower() == "yes"), 0)
                implied_prob = float(prices[yes_idx])  # type: ignore[arg-type]

                markets.append({
                    "question": question,
                    "implied_probability": round(implied_prob, 4),
                    "outcomes": [
                        {"name": name, "probability": round(float(price), 4)}  # type: ignore[arg-type]
                        for name, price in zip(outcomes, prices)
                    ],
                    "volume_usd": round(volume, 2),
                    "liquidity_usd": round(liquidity, 2),
                    "end_date": end_raw or None,
                    "slug": event.get("slug"),
                })

        markets.sort(key=lambda m: (m["liquidity_usd"], m["volume_usd"]), reverse=True)
        return markets[:max(1, int(max_markets))], dropped

    def search_markets(
        self,
        query: str,
        *,
        limit: int = 10,
        min_liquidity: float = 1000.0,
        offline: bool = False,
        ledger: Optional[ProvenanceLedger] = None,
        now_utc: Optional[datetime.datetime] = None,
    ) -> Dict[str, Any]:
        """Search open Polymarket markets for `query` with dedup, cache, and provenance."""
        clean_q = (query or "").strip()
        eff_now = now_utc or datetime.datetime.now(datetime.timezone.utc)
        as_of_utc = eff_now.isoformat().replace("+00:00", "Z")
        cache_key = f"polymarket:{clean_q.lower()}:{int(limit)}:{int(min_liquidity)}"

        if not clean_q:
            return {
                "query": "",
                "source_tag": SOURCE_TAG,
                "status": "empty_query",
                "advisory_only": True,
                "markets": [],
                "dropped_malformed": 0,
                "cached": False,
                "as_of_utc": as_of_utc,
                "ledger_id": None,
            }

        if offline:
            payload = {
                "query": clean_q,
                "source_tag": SOURCE_TAG,
                "status": "offline_fallback",
                "advisory_only": True,
                "markets": [],
                "dropped_malformed": 0,
                "cached": False,
                "as_of_utc": as_of_utc,
                "ledger_id": None,
            }
            if ledger is not None:
                payload["ledger_id"] = self._record(ledger, clean_q, payload)
            return payload

        def _fetch() -> Dict[str, Any]:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return {**cached, "cached": True}

            params = urllib.parse.urlencode({"q": clean_q, "limit_per_type": str(max(1, int(limit)))})
            url = f"{GAMMA_PUBLIC_SEARCH_URL}?{params}"
            try:
                body = self._http_get_json(url, self.timeout_s)
                markets, dropped = self._parse_markets(
                    body,
                    min_liquidity=min_liquidity,
                    max_markets=limit,
                    now_utc=eff_now,
                )
                result = {
                    "query": clean_q,
                    "source_tag": SOURCE_TAG,
                    "status": "ok",
                    "advisory_only": True,
                    "markets": markets,
                    "dropped_malformed": dropped,
                    "cached": False,
                    "as_of_utc": as_of_utc,
                    "url": url,
                }
                self._cache_set(cache_key, result)
                return result
            except Exception as exc:
                return {
                    "query": clean_q,
                    "source_tag": SOURCE_TAG,
                    "status": "unavailable",
                    "advisory_only": True,
                    "error": str(exc),
                    "markets": [],
                    "dropped_malformed": 0,
                    "cached": False,
                    "as_of_utc": as_of_utc,
                }

        res = once_per_turn(
            f"polymarket:{cache_key}",
            _fetch,
            keep_if=lambda r: isinstance(r, dict) and r.get("status") == "ok",
        )
        out = dict(res)
        out["ledger_id"] = self._record(ledger, clean_q, out) if ledger is not None else None
        return out

    @staticmethod
    def _record(ledger: ProvenanceLedger, query: str, payload: Dict[str, Any]) -> str:
        return ledger.record(
            tool="PolymarketProvider.search_markets",
            inputs={"query": query, "status": payload.get("status")},
            output=f"{len(payload.get('markets') or [])} open market(s) ({payload.get('status')})",
            source=payload.get("url") or GAMMA_PUBLIC_SEARCH_URL,
            source_tag=SOURCE_TAG,
            payload=payload,
            notes="Read-only advisory prediction-market odds (never overrides quant/risk gates)",
        )
