"""
tools/oxylabs_web_api.py
Oxylabs Web API runtime client following https://developers.oxylabs.io/products/web-api/for-agents.md.

Implements:
- Base URL: https://webapi.oxylabs.io
- Auth: Authorization: Bearer $OXYLABS_WEB_API_KEY (loaded from env / .env, never hardcoded or logged)
- Endpoints: POST /v1/search, POST /v1/search/companies, POST /v1/scrape, GET /v1/scrapers
- Timeout: ~150s
- Retries: transport timeouts and HTTP 408/429/5xx only, exponential backoff with jitter, max 3 attempts
- Non-retryable 400/401: surfaced with RFC 9457 field pointers/detail or clear auth message
- Skeletal/empty scrape recovery:
  1) Retry once with run_js=True
  2) If still empty/skeletal and URL is on a country TLD (skipping brand ccTLDs .io/.ai/.co/.me),
     retry once more with run_js=True and location=<ISO-2>, then report page as unreadable.
"""

from __future__ import annotations

import logging
import os
import random
import re
import time
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

import httpx

try:
    from dotenv import load_dotenv
    load_dotenv(override=False)
except Exception:
    pass


logger = logging.getLogger(__name__)

API_BASE_URL = "https://webapi.oxylabs.io"
DEFAULT_TIMEOUT_SECONDS = 150.0
RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}

# Brand-use ccTLDs that must NOT trigger country-location retries
BRAND_USE_CCTLDS = {"io", "ai", "co", "me", "tv", "sh", "gg", "ly", "to", "cc", "fm"}

# Multi-part and single-part country TLDs -> ISO 3166-1 alpha-2 country code
COUNTRY_TLD_MAP: Dict[str, str] = {
    "co.uk": "GB",
    "org.uk": "GB",
    "ac.uk": "GB",
    "uk": "GB",
    "lt": "LT",
    "es": "ES",
    "de": "DE",
    "fr": "FR",
    "it": "IT",
    "nl": "NL",
    "pl": "PL",
    "se": "SE",
    "no": "NO",
    "dk": "DK",
    "fi": "FI",
    "ch": "CH",
    "at": "AT",
    "be": "BE",
    "pt": "PT",
    "ie": "IE",
    "ca": "CA",
    "au": "AU",
    "com.au": "AU",
    "jp": "JP",
    "co.jp": "JP",
    "in": "IN",
    "co.in": "IN",
    "sg": "SG",
    "br": "BR",
    "com.br": "BR",
    "mx": "MX",
}

_SKELETAL_MARKERS = (
    "enable javascript",
    "javascript is required",
    "please enable cookies",
    "just a moment...",
    "checking your browser",
)


class WebApiError(RuntimeError):
    """Base error for Oxylabs Web API failures."""

    def __init__(self, message: str, status_code: Optional[int] = None, request_id: Optional[str] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.request_id = request_id


class AuthenticationError(WebApiError):
    """Raised on HTTP 401 or missing API key. Never retried."""


def _get_api_key() -> str:
    key = os.environ.get("OXYLABS_WEB_API_KEY", "").strip()
    if not key:
        raise AuthenticationError(
            "OXYLABS_WEB_API_KEY is not set — set it in the environment or .env and ask the user if missing."
        )
    return key


def _validate_location(location: Optional[str]) -> Optional[str]:
    if location is None:
        return None
    loc = str(location).strip().upper()
    if not loc:
        return None
    if not re.fullmatch(r"[A-Z]{2}", loc):
        raise WebApiError(f"Invalid location '{location}': must be an ISO 3166-1 alpha-2 code (e.g. 'US', 'GB').")
    return loc


def infer_country_from_url(url: str) -> Optional[str]:
    """
    Infer ISO 3166-1 alpha-2 country code from a country TLD, skipping brand-use ccTLDs
    such as .io, .ai, .co, .me.
    """
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    if not host or "." not in host:
        return None
    parts = host.split(".")
    if len(parts) >= 3:
        two_part = f"{parts[-2]}.{parts[-1]}"
        if two_part in COUNTRY_TLD_MAP:
            return COUNTRY_TLD_MAP[two_part]
    tld = parts[-1]
    if tld in BRAND_USE_CCTLDS:
        return None
    return COUNTRY_TLD_MAP.get(tld)


def is_empty_or_skeletal(content: Any) -> bool:
    """Return True if scraped content is None, empty, or a minimal JS-shell placeholder."""
    if content is None:
        return True
    if isinstance(content, (dict, list)):
        return len(content) == 0
    text = str(content).strip()
    if len(text) < 80:
        return True
    lower = text.lower()
    if len(text) < 400 and any(marker in lower for marker in _SKELETAL_MARKERS):
        return True
    return False


class OxylabsWebApiClient:
    """
    Runtime HTTP client for the Oxylabs Web API (`https://webapi.oxylabs.io`).
    Supports dependency-injected `httpx.BaseTransport` for deterministic testing.
    """

    def __init__(
        self,
        base_url: str = API_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_attempts: int = 3,
        transport: Optional[httpx.BaseTransport] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.max_attempts = max(1, int(max_attempts))
        self._transport = transport
        self._sleep = sleep_fn
        self._url_cache: Dict[str, Dict[str, Any]] = {}

    def _build_client(self) -> httpx.Client:
        kwargs: Dict[str, Any] = {"timeout": self.timeout, "follow_redirects": True}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.Client(**kwargs)

    @staticmethod
    def _extract_request_id(data: Any) -> Optional[str]:
        if isinstance(data, dict):
            meta = data.get("metadata")
            if isinstance(meta, dict) and meta.get("request_id") is not None:
                return str(meta["request_id"])
        return None

    @staticmethod
    def _format_error_detail(resp: httpx.Response) -> tuple[str, Optional[str]]:
        req_id: Optional[str] = None
        try:
            problem = resp.json()
            req_id = OxylabsWebApiClient._extract_request_id(problem)
            title = problem.get("title") or f"HTTP_{resp.status_code}"
            detail = problem.get("detail") or ""
            errors = problem.get("errors") or []
            if errors and isinstance(errors, list):
                err_parts = [
                    f"{e.get('pointer', '?')}: {e.get('detail', '')}"
                    for e in errors
                    if isinstance(e, dict)
                ]
                if err_parts:
                    detail = f"{detail} [{'; '.join(err_parts)}]".strip()
            msg = f"{title}: {detail}".strip(": ")
            return msg, req_id
        except Exception:
            return (resp.text[:300] or f"HTTP {resp.status_code}"), req_id

    def _request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {_get_api_key()}",
            "Content-Type": "application/json",
        }
        url = f"{self.base_url}{path}"

        with self._build_client() as client:
            for attempt in range(1, self.max_attempts + 1):
                try:
                    resp = client.request(method, url, json=payload, headers=headers)
                except httpx.TimeoutException as exc:
                    if attempt == self.max_attempts:
                        raise WebApiError(f"{path} -> timed out after {self.max_attempts} attempts") from exc
                    self._sleep(2**attempt + random.random())
                    continue
                except httpx.RequestError as exc:
                    if attempt == self.max_attempts:
                        raise WebApiError(f"{path} -> transport error: {type(exc).__name__}") from exc
                    self._sleep(2**attempt + random.random())
                    continue

                if 200 <= resp.status_code < 300:
                    data = resp.json()
                    req_id = self._extract_request_id(data)
                    if req_id:
                        logger.info("Oxylabs %s %s succeeded (status=%s, request_id=%s)", method, path, resp.status_code, req_id)
                    return data

                if resp.status_code == 401:
                    _, req_id = self._format_error_detail(resp)
                    logger.error("Oxylabs %s %s failed 401 (request_id=%s)", method, path, req_id)
                    raise AuthenticationError(
                        "401 — the API key was rejected. Stop and tell the user.",
                        status_code=401,
                        request_id=req_id,
                    )

                detail, req_id = self._format_error_detail(resp)
                if req_id:
                    logger.warning("Oxylabs %s %s failed (status=%s, request_id=%s): %s", method, path, resp.status_code, req_id, detail)

                if resp.status_code not in RETRYABLE_STATUS_CODES or attempt == self.max_attempts:
                    raise WebApiError(
                        f"{path} -> {resp.status_code}: {detail}",
                        status_code=resp.status_code,
                        request_id=req_id,
                    )

                self._sleep(2**attempt + random.random())

        raise WebApiError(f"{path} -> exhausted retries")

    def search(
        self,
        query: str,
        max_results: int = 10,
        location: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Call POST /v1/search with validated query (<=2048), max_results (1..20), and optional ISO-2 location."""
        q = str(query or "").strip()
        if not q or len(q) > 2048:
            raise WebApiError("query must be between 1 and 2048 characters.")
        capped_results = max(1, min(20, int(max_results)))
        payload: Dict[str, Any] = {"query": q, "max_results": capped_results}
        loc = _validate_location(location)
        if loc:
            payload["location"] = loc
        return self._request("POST", "/v1/search", payload=payload)

    def search_companies(self, query: str, max_results: int = 10) -> Dict[str, Any]:
        """Call POST /v1/search/companies (location is intentionally omitted per API spec)."""
        q = str(query or "").strip()
        if not q or len(q) > 2048:
            raise WebApiError("query must be between 1 and 2048 characters.")
        capped_results = max(1, min(20, int(max_results)))
        return self._request("POST", "/v1/search/companies", payload={"query": q, "max_results": capped_results})

    def list_scrapers(self) -> Dict[str, Any]:
        """Call GET /v1/scrapers for endpoint discovery."""
        return self._request("GET", "/v1/scrapers")

    def scrape(
        self,
        url: str,
        fmt: str = "markdown",
        location: Optional[str] = None,
        run_js: bool = False,
        use_cache: bool = True,
    ) -> Dict[str, Any]:
        """
        Call POST /v1/scrape with automatic skeletal/empty recovery:
        1) Initial request (run_js=False by default)
        2) If empty/skeletal: retry once with run_js=True
        3) If still empty/skeletal and URL has a country TLD (excluding brand ccTLDs),
           retry once more with run_js=True and location=<country>.
        4) If still empty/skeletal: raise WebApiError reporting the page as unreadable.
        """
        clean_url = str(url or "").strip()
        if not clean_url.startswith(("http://", "https://")):
            raise WebApiError(f"Invalid URL '{url}': must be absolute http/https.")
        loc = _validate_location(location)

        if use_cache and clean_url in self._url_cache:
            return self._url_cache[clean_url]

        def _do_scrape(js_flag: bool, loc_code: Optional[str]) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
            pl: Dict[str, Any] = {"url": clean_url, "output": [fmt]}
            if js_flag:
                pl["run_js"] = True
            if loc_code:
                pl["location"] = loc_code
            raw = self._request("POST", "/v1/scrape", payload=pl)
            req_id = self._extract_request_id(raw)
            res_list = raw.get("results") or []
            first = res_list[0] if res_list else None
            if first is not None and req_id and "request_id" not in first:
                first = {**first, "request_id": req_id}
            return first, req_id

        # Attempt 1: default (fast, no JS unless caller explicitly passed run_js=True)
        first_res, last_req_id = _do_scrape(run_js, loc)
        content = first_res.get(fmt) if isinstance(first_res, dict) else None

        # Attempt 2: retry once with run_js=True if empty/skeletal
        if is_empty_or_skeletal(content) and not run_js:
            first_res, last_req_id = _do_scrape(True, loc)
            content = first_res.get(fmt) if isinstance(first_res, dict) else None

        # Attempt 3: if still empty/skeletal and on a country TLD, retry with run_js=True + country location
        if is_empty_or_skeletal(content):
            tld_country = infer_country_from_url(clean_url)
            if tld_country and tld_country != loc:
                first_res, last_req_id = _do_scrape(True, tld_country)
                content = first_res.get(fmt) if isinstance(first_res, dict) else None

        if is_empty_or_skeletal(content) or not isinstance(first_res, dict):
            raise WebApiError(
                f"Page unreadable after JS and country-TLD retries: {clean_url}",
                request_id=last_req_id,
            )

        if use_cache:
            self._url_cache[clean_url] = first_res
        return first_res

    def research(
        self,
        question: str,
        read_top: int = 2,
        location: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Search -> scrape top URLs as markdown, preserving URLs and reporting per-URL failures."""
        search_resp = self.search(question, max_results=10, location=location)
        hits = (search_resp.get("results") or [])[: max(1, int(read_top))]
        pages: List[Dict[str, Any]] = []
        for hit in hits:
            hit_url = str(hit.get("url") or "").strip()
            hit_title = str(hit.get("title") or "").strip()
            if not hit_url:
                continue
            try:
                page = self.scrape(hit_url, fmt="markdown", location=location)
                pages.append({
                    "url": page.get("url") or hit_url,
                    "title": hit_title,
                    "content": page.get("markdown", ""),
                    "request_id": page.get("request_id"),
                })
            except AuthenticationError:
                raise
            except WebApiError as exc:
                pages.append({
                    "url": hit_url,
                    "title": hit_title,
                    "error": str(exc),
                    "request_id": exc.request_id,
                })
        return pages
