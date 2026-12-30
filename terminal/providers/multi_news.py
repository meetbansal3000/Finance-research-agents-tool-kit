"""Free ($0) multi-source company news provider via Google News RSS & Yahoo Finance RSS."""

from __future__ import annotations

import asyncio
import datetime as dt
import email.utils
import hashlib
import html
import logging
import re
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

try:
    from defusedxml import ElementTree as ET
    from defusedxml.common import DefusedXmlException
    _HAS_DEFUSEDXML = True
except ImportError:
    import xml.etree.ElementTree as ET  # type: ignore[no-redef]
    DefusedXmlException = ValueError  # type: ignore[misc,assignment]
    _HAS_DEFUSEDXML = False

import httpx

from terminal.cache import SQLiteTTLCache
from terminal.config import TerminalConfig, get_config
from terminal.providers.alpaca_feed import is_crypto_symbol, normalize_symbol
from terminal.providers.base import NewsItem

logger = logging.getLogger(__name__)

GOOGLE_NEWS_RSS_URL = "https://news.google.com/rss/search"
YAHOO_FINANCE_RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline"

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


def _strip_html(text: str) -> str:
    if not text:
        return ""
    unescaped = html.unescape(text)
    cleaned = _HTML_TAG_RE.sub(" ", unescaped)
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def _parse_rss_datetime(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        parsed = email.utils.parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    except Exception:
        pass
    try:
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        parsed_iso = dt.datetime.fromisoformat(iso_text)
        if parsed_iso.tzinfo is None:
            parsed_iso = parsed_iso.replace(tzinfo=dt.timezone.utc)
        return parsed_iso.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    except Exception:
        return text


def _to_yahoo_symbol(symbol: str) -> str:
    norm = normalize_symbol(symbol)
    if "/" in norm:
        return norm.replace("/", "-")
    return norm.replace(".", "-")


def _parse_rss_items(
    xml_text: str,
    symbol: str,
    provider_label: str,
    limit: int,
) -> List[NewsItem]:
    if not xml_text or not xml_text.strip():
        return []
    if not _HAS_DEFUSEDXML and re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", xml_text, re.IGNORECASE):
        logger.warning("Rejected XML containing DTD/ENTITY for %s (%s)", provider_label, symbol)
        return []
    try:
        root = ET.fromstring(xml_text)
    except (ET.ParseError, DefusedXmlException) as exc:
        logger.debug("RSS parse failed for %s (%s): %s", provider_label, symbol, exc)
        return []

    items: List[NewsItem] = []
    for elem in root.findall(".//item"):
        title = _strip_html(elem.findtext("title") or "")
        if not title:
            continue
        link = (elem.findtext("link") or "").strip()
        pub_raw = elem.findtext("pubDate") or elem.findtext("published") or ""
        published_at = _parse_rss_datetime(pub_raw)
        desc = _strip_html(elem.findtext("description") or "")
        if desc.lower() == title.lower():
            desc = ""

        # Google News RSS embeds <source>Publisher</source> and often appends " - Publisher" to title
        rss_source = _strip_html(elem.findtext("source") or "")
        if provider_label == "Google News" and rss_source:
            suffix = f" - {rss_source}"
            if title.endswith(suffix):
                title = title[: -len(suffix)].strip()
            source_label = f"Google News ({rss_source})"
        else:
            source_label = provider_label

        guid = (elem.findtext("guid") or link or title).strip()
        item_id = hashlib.sha256(f"{provider_label}:{guid}".encode("utf-8")).hexdigest()[:16]
        items.append(
            NewsItem(
                id=f"{provider_label.lower().replace(' ', '-')}-{item_id}",
                headline=title,
                summary=desc[:400],
                source=source_label,
                url=link,
                published_at=published_at,
                symbols=[symbol],
            )
        )
        if len(items) >= limit:
            break
    return items


class MultiSourceNewsProvider:
    """Concurrent zero-cost company news aggregator (Google News RSS + Yahoo Finance RSS)."""

    def __init__(
        self,
        config: Optional[TerminalConfig] = None,
        cache: Optional[SQLiteTTLCache] = None,
        client: Optional[httpx.AsyncClient] = None,
        timeout: float = 6.0,
    ) -> None:
        self.config = config or get_config()
        self.cache = cache or SQLiteTTLCache(self.config.cache_db)
        self._external_client = client
        self._owned_client: Optional[httpx.AsyncClient] = None
        self.timeout = max(1.0, float(timeout))

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None or self._owned_client.is_closed:
            self._owned_client = httpx.AsyncClient(
                timeout=self.timeout,
                follow_redirects=True,
                headers={"User-Agent": "MeridianTerminal/3.0 (+https://meridian.local)"},
            )
        return self._owned_client

    async def aclose(self) -> None:
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()

    async def get_google_news(self, symbol: str, limit: int = 15) -> Dict[str, Any]:
        norm = normalize_symbol(symbol)
        if not norm:
            return {"items": [], "enabled": True, "warnings": [], "provider": "Google News"}

        cache_key = f"rss:google:{norm}:{limit}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return {
                "items": [NewsItem(**it) for it in cached.get("items", [])],
                "enabled": True,
                "warnings": list(cached.get("warnings", [])),
                "provider": "Google News",
            }

        warnings: List[str] = []
        items: List[NewsItem] = []
        is_in = norm.endswith((".NS", ".BO")) or norm.startswith(("NSE:", "BSE:"))
        if is_crypto_symbol(norm):
            query = f"{norm.split('/', 1)[0]} crypto when:7d"
            url = f"{GOOGLE_NEWS_RSS_URL}?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
        elif is_in:
            base_q = norm[:-3] if norm.endswith((".NS", ".BO")) else norm.split(":", 1)[-1]
            query = f"{base_q} NSE stock when:7d"
            url = f"{GOOGLE_NEWS_RSS_URL}?q={quote_plus(query)}&hl=en-IN&gl=IN&ceid=IN:en"
        else:
            query = f"{norm} stock when:7d"
            url = f"{GOOGLE_NEWS_RSS_URL}?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"

        try:
            resp = await asyncio.wait_for(self._get_client().get(url), timeout=self.timeout)
            if resp.status_code >= 400:
                warnings.append(f"Google News RSS HTTP {resp.status_code} for {norm}")
            else:
                items = _parse_rss_items(resp.text, norm, "Google News", limit)
                self.cache.set(
                    cache_key,
                    {"items": [it.model_dump() for it in items], "warnings": warnings},
                    ttl_seconds=self.config.news_ttl,
                )
        except Exception as exc:
            warnings.append(f"Google News RSS unavailable for {norm}: {exc}")

        return {"items": items, "enabled": bool(items) or not warnings, "warnings": warnings, "provider": "Google News"}

    async def get_yahoo_news(self, symbol: str, limit: int = 15) -> Dict[str, Any]:
        norm = normalize_symbol(symbol)
        if not norm:
            return {"items": [], "enabled": True, "warnings": [], "provider": "Yahoo Finance"}

        cache_key = f"rss:yahoo:{norm}:{limit}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return {
                "items": [NewsItem(**it) for it in cached.get("items", [])],
                "enabled": True,
                "warnings": list(cached.get("warnings", [])),
                "provider": "Yahoo Finance",
            }

        warnings: List[str] = []
        items: List[NewsItem] = []
        is_in = norm.endswith((".NS", ".BO"))
        yahoo_sym = norm if is_in else _to_yahoo_symbol(norm)
        region_q = "region=IN&lang=en-IN" if is_in else "region=US&lang=en-US"
        url = f"{YAHOO_FINANCE_RSS_URL}?s={quote_plus(yahoo_sym)}&{region_q}"

        try:
            resp = await asyncio.wait_for(self._get_client().get(url), timeout=self.timeout)
            if resp.status_code >= 400:
                warnings.append(f"Yahoo Finance RSS HTTP {resp.status_code} for {norm}")
            else:
                items = _parse_rss_items(resp.text, norm, "Yahoo Finance", limit)
                self.cache.set(
                    cache_key,
                    {"items": [it.model_dump() for it in items], "warnings": warnings},
                    ttl_seconds=self.config.news_ttl,
                )
        except Exception as exc:
            warnings.append(f"Yahoo Finance RSS unavailable for {norm}: {exc}")

        return {"items": items, "enabled": bool(items) or not warnings, "warnings": warnings, "provider": "Yahoo Finance"}

    async def get_rss_news(self, symbol: str, limit: int = 20) -> Dict[str, Any]:
        norm = normalize_symbol(symbol)
        per_source = max(5, min(int(limit), 25))
        google_res, yahoo_res = await asyncio.gather(
            self.get_google_news(norm, limit=per_source),
            self.get_yahoo_news(norm, limit=per_source),
            return_exceptions=True,
        )

        items: List[Dict[str, Any]] = []
        warnings: List[str] = []
        sources_used: List[str] = []

        for label, res in (("Google News", google_res), ("Yahoo Finance", yahoo_res)):
            if isinstance(res, Exception):
                warnings.append(f"{label} RSS error: {res}")
                continue
            warnings.extend(res.get("warnings", []))
            res_items = res.get("items", [])
            if res_items:
                sources_used.append(label)
            for it in res_items:
                d = it.model_dump() if hasattr(it, "model_dump") else dict(it)
                d["provider"] = label
                items.append(d)

        return {
            "symbol": norm,
            "items": items,
            "sources_used": sources_used,
            "warnings": warnings,
        }
