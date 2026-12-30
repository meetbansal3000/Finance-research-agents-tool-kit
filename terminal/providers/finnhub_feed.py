"""Finnhub news, insider transactions, EPS surprises, and analyst recommendations provider."""

from __future__ import annotations

import datetime as dt
import logging
import re
from typing import Any, Dict, List, Optional

import httpx

from terminal.cache import AsyncTokenBucket, SQLiteTTLCache
from terminal.config import TerminalConfig, get_config
from terminal.providers.base import NewsItem, NewsProvider

logger = logging.getLogger(__name__)

FINNHUB_BASE_URL = "https://finnhub.io/api/v1"
_SECRET_QS_RE = re.compile(r"([?&](?:token|api_key|apikey|key)=)[^&\s\"'<>]+", re.IGNORECASE)


def _sanitize_error(exc: Exception, secret: str = "") -> str:
    msg = str(exc)
    if secret:
        msg = msg.replace(secret, "***")
    return _SECRET_QS_RE.sub(r"\1***", msg)


def _epoch_to_iso(ts: Any) -> str:
    try:
        num = float(ts)
        if num <= 0:
            return ""
        return dt.datetime.fromtimestamp(num, tz=dt.timezone.utc).isoformat()
    except (TypeError, ValueError):
        return str(ts or "")


class FinnhubProvider(NewsProvider):
    """Rate-limited and SQLite-cached Finnhub intelligence provider."""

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
            self.config.finnhub_rpm,
            self.config.finnhub_burst,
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

    async def _get_json(self, path: str, params: Dict[str, Any]) -> Any:
        await self.rate_limiter.acquire()
        client = self._get_client()
        query = dict(params)
        query["token"] = self.config.finnhub_api_key
        resp = await client.get(f"{FINNHUB_BASE_URL}{path}", params=query)
        resp.raise_for_status()
        return resp.json()

    async def get_news(
        self,
        symbol: str,
        limit: int = 20,
    ) -> Dict[str, Any]:
        sym = (symbol or "").strip().upper()
        limit = max(1, min(int(limit), 50))
        if not self.config.has_finnhub_key:
            return {
                "symbol": sym,
                "items": [],
                "warnings": ["Finnhub API key not configured (FINNHUB_API_KEY)"],
                "enabled": False,
                "source": "finnhub",
            }

        cache_key = f"finnhub:news:{sym}:{limit}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return {
                "symbol": sym,
                "items": [NewsItem(**it) for it in cached.get("items", [])],
                "warnings": list(cached.get("warnings", [])),
                "enabled": True,
                "source": "finnhub",
            }

        warnings: List[str] = []
        items: List[NewsItem] = []

        try:
            if "/" in sym:
                raw = await self._get_json("/news", {"category": "crypto"})
                base_ticker = sym.split("/", 1)[0]
                rows = [
                    r
                    for r in (raw if isinstance(raw, list) else [])
                    if base_ticker in str(r.get("headline", "")).upper()
                    or base_ticker in str(r.get("related", "")).upper()
                ]
                if not rows and isinstance(raw, list):
                    rows = raw[:limit]
            else:
                today = dt.datetime.now(dt.timezone.utc).date()
                date_from = (today - dt.timedelta(days=30)).isoformat()
                raw = await self._get_json(
                    "/company-news",
                    {"symbol": sym, "from": date_from, "to": today.isoformat()},
                )
                rows = raw if isinstance(raw, list) else []

            for row in rows[:limit]:
                if not isinstance(row, dict):
                    continue
                items.append(
                    NewsItem(
                        id=str(row.get("id", "")),
                        headline=str(row.get("headline", "")),
                        summary=str(row.get("summary", "") or ""),
                        source=str(row.get("source", "finnhub") or "finnhub"),
                        url=str(row.get("url", "") or ""),
                        published_at=_epoch_to_iso(row.get("datetime")),
                        symbols=[sym],
                    )
                )

            self.cache.set(
                cache_key,
                {"items": [it.model_dump() for it in items], "warnings": warnings},
                ttl_seconds=self.config.finnhub_ttl,
            )
        except httpx.HTTPError as exc:
            warnings.append(f"Finnhub news HTTP error for {sym}: {_sanitize_error(exc, self.config.finnhub_api_key)}")
        except Exception as exc:
            warnings.append(f"Finnhub news error for {sym}: {_sanitize_error(exc, self.config.finnhub_api_key)}")

        return {
            "symbol": sym,
            "items": items,
            "warnings": warnings,
            "enabled": True,
            "source": "finnhub",
        }

    async def get_company_bundle(
        self,
        symbol: str,
        news_limit: int = 20,
    ) -> Dict[str, Any]:
        """Return news, insider transactions, 4Q EPS surprises, and analyst recommendation trends."""
        sym = (symbol or "").strip().upper()
        if not self.config.has_finnhub_key:
            return {
                "symbol": sym,
                "enabled": False,
                "news": [],
                "insider_transactions": [],
                "eps_surprises": [],
                "recommendations": [],
                "warnings": ["Finnhub API key not configured (FINNHUB_API_KEY)"],
                "source": "finnhub",
            }

        cache_key = f"finnhub:bundle:{sym}:{news_limit}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return {
                "symbol": sym,
                "enabled": True,
                "news": [NewsItem(**it) for it in cached.get("news", [])],
                "insider_transactions": list(cached.get("insider_transactions", [])),
                "eps_surprises": list(cached.get("eps_surprises", [])),
                "recommendations": list(cached.get("recommendations", [])),
                "warnings": list(cached.get("warnings", [])),
                "source": "finnhub",
            }

        warnings: List[str] = []
        news_res = await self.get_news(sym, limit=news_limit)
        warnings.extend(news_res.get("warnings", []))
        news_items: List[NewsItem] = list(news_res.get("items", []))

        insider_tx: List[Dict[str, Any]] = []
        eps_surprises: List[Dict[str, Any]] = []
        recommendations: List[Dict[str, Any]] = []

        if "/" in sym:
            warnings.append(f"Finnhub insider/EPS/analyst data applies to equities only (skipped for {sym})")
        else:
            # Insider transactions
            try:
                raw_insider = await self._get_json("/stock/insider-transactions", {"symbol": sym})
                for row in (raw_insider.get("data", []) if isinstance(raw_insider, dict) else [])[:15]:
                    insider_tx.append(
                        {
                            "name": row.get("name", ""),
                            "share": row.get("share"),
                            "change": row.get("change"),
                            "filing_date": row.get("filingDate", ""),
                            "transaction_date": row.get("transactionDate", ""),
                            "transaction_code": row.get("transactionCode", ""),
                            "transaction_price": row.get("transactionPrice"),
                        }
                    )
            except Exception as exc:
                warnings.append(
                    f"Finnhub insider transactions error for {sym}: {_sanitize_error(exc, self.config.finnhub_api_key)}"
                )

            # 4-quarter EPS surprises
            try:
                raw_eps = await self._get_json("/stock/earnings", {"symbol": sym, "limit": 4})
                for row in (raw_eps if isinstance(raw_eps, list) else [])[:4]:
                    eps_surprises.append(
                        {
                            "period": row.get("period", ""),
                            "quarter": row.get("quarter"),
                            "year": row.get("year"),
                            "actual": row.get("actual"),
                            "estimate": row.get("estimate"),
                            "surprise": row.get("surprise"),
                            "surprise_percent": row.get("surprisePercent"),
                        }
                    )
            except Exception as exc:
                warnings.append(
                    f"Finnhub EPS surprises error for {sym}: {_sanitize_error(exc, self.config.finnhub_api_key)}"
                )

            # Analyst recommendation trends
            try:
                raw_rec = await self._get_json("/stock/recommendation", {"symbol": sym})
                for row in (raw_rec if isinstance(raw_rec, list) else [])[:6]:
                    recommendations.append(
                        {
                            "period": row.get("period", ""),
                            "strong_buy": row.get("strongBuy", 0),
                            "buy": row.get("buy", 0),
                            "hold": row.get("hold", 0),
                            "sell": row.get("sell", 0),
                            "strong_sell": row.get("strongSell", 0),
                        }
                    )
            except Exception as exc:
                warnings.append(
                    f"Finnhub recommendations error for {sym}: {_sanitize_error(exc, self.config.finnhub_api_key)}"
                )

        bundle = {
            "symbol": sym,
            "enabled": True,
            "news": news_items,
            "insider_transactions": insider_tx,
            "eps_surprises": eps_surprises,
            "recommendations": recommendations,
            "warnings": warnings,
            "source": "finnhub",
        }
        self.cache.set(
            cache_key,
            {
                "news": [it.model_dump() for it in news_items],
                "insider_transactions": insider_tx,
                "eps_surprises": eps_surprises,
                "recommendations": recommendations,
                "warnings": warnings,
            },
            ttl_seconds=self.config.finnhub_ttl,
        )
        return bundle
