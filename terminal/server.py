"""FastAPI backend server and WebSocket market stream for Meridian Terminal."""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import logging
import math
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from tools.auth_gate import (
    AUTH_COOKIE_NAME,
    authenticate_user,
    create_session_token,
    is_auth_enabled,
    parse_auth_users,
    verify_session_token,
)

from terminal.cache import SQLiteTTLCache
from terminal.config import TerminalConfig, get_config
from terminal.desk_bridge import DeskBridge
from terminal.market_hub import MarketHub, normalize_symbol
from terminal.providers.alpaca_feed import AlpacaMarketProvider
from terminal.providers.edgar_provider import EdgarProvider
from terminal.providers.finnhub_feed import FinnhubProvider
from terminal.providers.fred_provider import FredProvider
from terminal.providers.kite_feed import KiteMarketProvider
from terminal.providers.massive_feed import MassiveProvider
from terminal.providers.multi_news import MultiSourceNewsProvider
from terminal.research_bridge import ResearchBridge
from tools.india_market import (
    INDIA_DEFAULT_WATCHLIST,
    INDIA_EXCHANGES,
    HybridIndiaMarketService,
    to_kite_symbol,
)
from tools.kite_cli_client import KiteCLIClient, KiteCLIError
from tools.nyse_imbalance import (
    AuctionOrder,
    NYSEImbalanceService,
    compute_auction_clearing_price,
    get_nyse_auction_clock,
)
from tools.related_companies import RelatedCompaniesService

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_RESEARCH_BODY_BYTES = 16 * 1024
_MAX_LOGIN_BODY_BYTES = 4 * 1024
_MAX_WS_MESSAGE_BYTES = 8 * 1024
_MAX_WS_SYMBOLS = 50
_ALLOWED_INDIA_EXCHANGES = frozenset({"NSE", "BSE", "NFO", "BFO", "MCX", "CDS", "BCD", "NCO"})
_ALLOWED_INDIA_PRODUCTS = frozenset({"CNC", "NRML", "MIS", "MTF", "BO", "CO"})
_ALLOWED_INDIA_VALIDITIES = frozenset({"DAY", "IOC", "TTL"})
_ALLOWED_INDIA_VARIETIES = frozenset({"regular", "amo", "co", "iceberg", "auction"})
_TRADINGSYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9&._-]{0,39}$")
_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,19}$")
_SECRET_QUERY_RE = re.compile(
    r"(?i)\b(token|api[_-]?key|apikey|key|secret|password|access_token)=([^\s&;,\"']+)"
)
_BOT_TOKEN_RE = re.compile(r"/bot[A-Za-z0-9:_-]+/")


def _sanitize_error_msg(text: Any, max_len: int = 240) -> str:
    """Scrub secret query parameters and bot tokens from error strings and cap length."""
    cleaned = str(text or "")
    cleaned = _SECRET_QUERY_RE.sub(r"\1=[REDACTED]", cleaned)
    cleaned = _BOT_TOKEN_RE.sub("/bot[REDACTED]/", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3] + "..."
    return cleaned


def _is_allowed_ws_origin(origin: Optional[str]) -> bool:
    """Allow missing Origin (CLI/tests), loopback HTTP(S) origins, or explicitly allowlisted origins."""
    if not origin or not origin.strip():
        return True
    cleaned = origin.strip()
    extra_raw = os.getenv("MERIDIAN_TERMINAL_ALLOWED_ORIGINS", "")
    if extra_raw:
        allowed_extra = {item.strip().rstrip("/").lower() for item in extra_raw.split(",") if item.strip()}
        if cleaned.rstrip("/").lower() in allowed_extra:
            return True
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        return False
    hostname = (parsed.hostname or "").lower()
    return hostname in _LOOPBACK_HOSTS


def _extract_request_token(headers: Any, query_token: Optional[str] = None) -> str:
    auth_header = str(headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        tok = auth_header[7:].strip()
        if tok:
            return tok
    x_tok = str(headers.get("x-meridian-token") or "").strip()
    if x_tok:
        return x_tok
    if query_token:
        return str(query_token).strip()
    return ""


def _is_authorized_token(headers: Any, query_token: Optional[str] = None) -> bool:
    """Enforce optional MERIDIAN_TERMINAL_API_TOKEN using constant-time comparison."""
    expected = os.getenv("MERIDIAN_TERMINAL_API_TOKEN", "").strip()
    if not expected:
        return True
    provided = _extract_request_token(headers, query_token=query_token)
    if not provided:
        return False
    return hmac.compare_digest(provided, expected)


def _has_valid_api_token(headers: Any, query_token: Optional[str] = None) -> bool:
    """Return True only when MERIDIAN_TERMINAL_API_TOKEN is configured and matched."""
    expected = os.getenv("MERIDIAN_TERMINAL_API_TOKEN", "").strip()
    if not expected:
        return False
    provided = _extract_request_token(headers, query_token=query_token)
    return bool(provided) and hmac.compare_digest(provided, expected)


def _is_https_request(request: Request) -> bool:
    """Detect HTTPS directly or via the first hop of X-Forwarded-Proto."""
    if request.url.scheme == "https":
        return True
    forwarded = request.headers.get("x-forwarded-proto", "")
    first_hop = forwarded.split(",")[0].strip().lower()
    return first_hop == "https"


def _is_session_authenticated(cookies: Any, headers: Any, query_token: Optional[str] = None) -> bool:
    """Check signed session cookie for an active user (or API token) when MERIDIAN_AUTH_ENABLED=true."""
    if not is_auth_enabled():
        return True
    session_cookie = str(cookies.get(AUTH_COOKIE_NAME) or "").strip() if cookies else ""
    if session_cookie:
        user = verify_session_token(session_cookie, expected_purpose="session")
        if user and user in parse_auth_users():
            return True
    return _has_valid_api_token(headers, query_token=query_token)


def _render_login_html(error_msg: str = "") -> str:
    import html as _html

    safe_err = _html.escape(error_msg) if error_msg else ""
    err_block = (
        f'<div style="background:#3f1d24;border:1px solid #ef4444;color:#fecaca;'
        f'padding:10px 12px;border-radius:8px;margin-bottom:14px;font-size:13px;">'
        f"{safe_err}</div>"
        if safe_err
        else ""
    )
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Meridian Terminal — Sign In</title>
</head>
<body style="margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
             background:#0b1120;color:#e2e8f0;font-family:system-ui,-apple-system,sans-serif;">
  <form method="post" action="/login"
        style="width:100%;max-width:360px;padding:28px;border-radius:12px;
               background:#111827;border:1px solid #1f2937;box-shadow:0 12px 32px rgba(0,0,0,0.45);">
    <h2 style="margin:0 0 6px;font-size:20px;color:#f8fafc;">◈ Meridian Terminal</h2>
    <p style="margin:0 0 18px;font-size:13px;color:#94a3b8;">Sign in with your User ID and password.</p>
    {err_block}
    <label style="display:block;font-size:12px;color:#cbd5e1;margin-bottom:6px;">User ID</label>
    <input name="username" type="text" required autocomplete="username"
           style="width:100%;box-sizing:border-box;padding:10px;margin-bottom:14px;border-radius:8px;
                  border:1px solid #334155;background:#0f172a;color:#f8fafc;font-size:14px;" />
    <label style="display:block;font-size:12px;color:#cbd5e1;margin-bottom:6px;">Password</label>
    <input name="password" type="password" required autocomplete="current-password"
           style="width:100%;box-sizing:border-box;padding:10px;margin-bottom:18px;border-radius:8px;
                  border:1px solid #334155;background:#0f172a;color:#f8fafc;font-size:14px;" />
    <button type="submit"
            style="width:100%;padding:10px;border:0;border-radius:8px;background:#10b981;
                   color:#042f2e;font-weight:700;font-size:14px;cursor:pointer;">Sign In</button>
    <div style="margin-top:14px;text-align:center;">
      <a href="/user-guide.pdf" target="_blank" rel="noopener noreferrer"
         style="color:#38bdf8;font-size:12.5px;text-decoration:none;">
        📄 Download Meridian User Guide (PDF)
      </a>
    </div>
  </form>
</body>
</html>"""


def _require_api_token(request: Request) -> None:
    if not _is_authorized_token(request.headers):
        raise HTTPException(status_code=401, detail="Unauthorized: valid API token required.")


def _to_jsonable(obj: Any) -> Any:
    """Convert Pydantic models and nested containers into JSON-serializable structures."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if isinstance(obj, list):
        return [_to_jsonable(item) for item in obj]
    if isinstance(obj, tuple):
        return [_to_jsonable(item) for item in obj]
    if isinstance(obj, dict):
        return {k: _to_jsonable(v) for k, v in obj.items()}
    return obj


async def _call_maybe_async(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Invoke a provider/bridge method whether it is sync or async."""
    result = fn(*args, **kwargs)
    if asyncio.iscoroutine(result):
        return await result
    return result


async def _call_sync_or_async(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Invoke an async function directly or offload a sync function to a worker thread."""
    if asyncio.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    result = await asyncio.to_thread(fn, *args, **kwargs)
    if asyncio.iscoroutine(result):
        return await result
    return result


class IndiaOrderPreviewRequest(BaseModel):
    """Strictly dry-run Indian market order preview payload (never submits live)."""

    exchange: str = Field(default="NSE", max_length=10)
    tradingsymbol: Optional[str] = Field(default=None, max_length=40)
    symbol: Optional[str] = Field(default=None, max_length=50)
    transaction_type: Optional[str] = Field(default=None, max_length=10)
    side: Optional[str] = Field(default=None, max_length=10)
    order_type: str = Field(default="LIMIT", max_length=10)
    quantity: int = Field(default=1, ge=1)
    product: str = Field(default="CNC", max_length=10)
    price: Optional[float] = Field(default=None)
    trigger_price: Optional[float] = Field(default=None)
    validity: str = Field(default="DAY", max_length=10)
    variety: str = Field(default="regular", max_length=16)
    market_protection: Optional[int] = Field(default=None)
    tag: Optional[str] = Field(default=None, max_length=20)
    confirm: bool = Field(default=False, description="Ignored: preview endpoint is strictly dry-run.")


class NYSEImbalanceIngestRequest(BaseModel):
    """Payload for ingesting NYSE Pillar / NOI CSV text or structured JSON rows."""

    csv_text: Optional[str] = None
    rows: Optional[List[Dict[str, Any]]] = None
    source: str = "user_upload"


class NYSEClearingSimRequest(BaseModel):
    """Payload for deterministic NYSE Rule 7.35P auction clearing-price simulation."""

    reference_price: float = Field(..., gt=0)
    lower_collar: Optional[float] = None
    upper_collar: Optional[float] = None
    orders: List[AuctionOrder] = Field(default_factory=list)


def _estimate_indian_statutory_charges(
    *,
    exchange: str,
    tradingsymbol: str,
    transaction_type: str,
    product: str,
    quantity: int,
    price: float,
) -> Dict[str, Any]:
    """Compute a transparent fallback estimate of Indian brokerage & statutory charges."""
    notional = max(0.0, float(quantity) * max(0.0, float(price)))
    exch = exchange.upper()
    prod = product.upper()
    side = transaction_type.upper()
    is_option = exch in {"NFO", "BFO"} and (tradingsymbol.endswith("CE") or tradingsymbol.endswith("PE"))

    if exch in {"NFO", "BFO"}:
        brokerage = 20.0 if notional > 0 else 0.0
    elif prod in {"CNC", "MTF"}:
        brokerage = 0.0
    else:
        brokerage = min(20.0, notional * 0.0003)

    if prod in {"CNC", "MTF"} and exch in {"NSE", "BSE"}:
        stt = notional * 0.001
    elif exch in {"NSE", "BSE"}:
        stt = notional * 0.00025 if side == "SELL" else 0.0
    elif is_option:
        stt = notional * 0.001 if side == "SELL" else 0.0
    else:
        stt = notional * 0.0002 if side == "SELL" else 0.0

    exch_rate = 0.0000297 if exch == "NSE" else (0.0000375 if exch == "BSE" else (0.0003503 if is_option else 0.0000173))
    exchange_txn = notional * exch_rate
    sebi = notional * 0.000001
    if side == "BUY":
        stamp_rate = 0.00015 if (prod in {"CNC", "MTF"} and exch in {"NSE", "BSE"}) else 0.00003
        stamp_duty = notional * stamp_rate
    else:
        stamp_duty = 0.0

    gst = 0.18 * (brokerage + exchange_txn + sebi)
    total = brokerage + stt + exchange_txn + sebi + stamp_duty + gst
    return {
        "brokerage": round(brokerage, 2),
        "stt": round(stt, 2),
        "exchange_txn": round(exchange_txn, 2),
        "sebi": round(sebi, 4),
        "stamp_duty": round(stamp_duty, 2),
        "gst": round(gst, 2),
        "total": round(total, 2),
    }


def create_app(
    config: Optional[TerminalConfig] = None,
    cache: Optional[SQLiteTTLCache] = None,
    market_hub: Optional[MarketHub] = None,
    desk_bridge: Optional[DeskBridge] = None,
    research_bridge: Optional[ResearchBridge] = None,
    edgar_provider: Optional[EdgarProvider] = None,
    finnhub_provider: Optional[FinnhubProvider] = None,
    fred_provider: Optional[FredProvider] = None,
    alpaca_provider: Optional[AlpacaMarketProvider] = None,
    multi_news_provider: Optional[MultiSourceNewsProvider] = None,
    massive_provider: Optional[MassiveProvider] = None,
    static_dir: Optional[Path] = None,
    india_market_service: Optional[HybridIndiaMarketService] = None,
    kite_provider: Optional[KiteMarketProvider] = None,
    kite_client: Optional[KiteCLIClient] = None,
    nyse_imbalance_service: Optional[NYSEImbalanceService] = None,
    related_companies_service: Optional[RelatedCompaniesService] = None,
) -> FastAPI:
    """Create and configure the Meridian Terminal FastAPI application."""
    cfg = config or get_config()
    owns_cache = cache is None
    shared_cache = cache or SQLiteTTLCache(cfg.cache_db)

    alpaca = alpaca_provider or AlpacaMarketProvider(config=cfg, cache=shared_cache)
    finnhub = finnhub_provider or FinnhubProvider(config=cfg, cache=shared_cache)
    edgar = edgar_provider or EdgarProvider(config=cfg, cache=shared_cache)
    fred = fred_provider or FredProvider(config=cfg, cache=shared_cache)
    massive: Optional[MassiveProvider] = massive_provider
    if massive is None and alpaca_provider is None and getattr(cfg, "has_massive_key", False):
        massive = MassiveProvider(config=cfg, cache=shared_cache)
    multi_news: Optional[MultiSourceNewsProvider] = multi_news_provider
    if multi_news is None and alpaca_provider is None and finnhub_provider is None:
        multi_news = MultiSourceNewsProvider(config=cfg, cache=shared_cache)

    hub = market_hub or MarketHub(
        config=cfg,
        cache=shared_cache,
        alpaca_provider=alpaca,
        massive_provider=massive,
    )
    portfolio_path = Path(cfg.portfolio_file) if getattr(cfg, "portfolio_file", None) else None
    desk = desk_bridge or DeskBridge(portfolio_file=portfolio_path)
    research = research_bridge or ResearchBridge(
        db_path=Path(cfg.cache_db),
        deep_researcher_url=getattr(cfg, "deep_researcher_url", None),
        deep_researcher_timeout=getattr(cfg, "deep_researcher_timeout", None),
    )

    kite_cli = kite_client or getattr(india_market_service, "kite_client", None) or KiteCLIClient()
    india_service = india_market_service or HybridIndiaMarketService(kite_client=kite_cli)
    kite_prov = kite_provider or KiteMarketProvider(
        market_service=india_service,
        config=cfg,
        cache=shared_cache,
    )
    nyse_imbalance = nyse_imbalance_service or NYSEImbalanceService()
    related_service = related_companies_service or RelatedCompaniesService(
        config=cfg,
        cache=shared_cache,
    )

    resolved_static_dir = Path(static_dir) if static_dir is not None else STATIC_DIR

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI):
        await hub.start()
        try:
            yield
        finally:
            await hub.stop()
            for prov in (finnhub, edgar, fred, massive, multi_news, related_service):
                if prov is None:
                    continue
                close_fn = getattr(prov, "aclose", None) or getattr(prov, "close", None)
                if callable(close_fn):
                    try:
                        await _call_maybe_async(close_fn)
                    except Exception as exc:
                        logger.debug("Error closing provider %s: %s", type(prov).__name__, exc)
            if owns_cache:
                shared_cache.close()

    fastapi_app = FastAPI(
        title="Meridian V3 Live Terminal",
        version="3.0.0",
        lifespan=lifespan,
    )

    fastapi_app.state.config = cfg
    fastapi_app.state.cache = shared_cache
    fastapi_app.state.market_hub = hub
    fastapi_app.state.desk_bridge = desk
    fastapi_app.state.research_bridge = research
    fastapi_app.state.edgar_provider = edgar
    fastapi_app.state.finnhub_provider = finnhub
    fastapi_app.state.fred_provider = fred
    fastapi_app.state.alpaca_provider = alpaca
    fastapi_app.state.multi_news_provider = multi_news
    fastapi_app.state.kite_client = kite_cli
    fastapi_app.state.india_market_service = india_service
    fastapi_app.state.kite_provider = kite_prov
    fastapi_app.state.nyse_imbalance_service = nyse_imbalance
    fastapi_app.state.related_companies_service = related_service

    fastapi_app.mount(
        "/static",
        StaticFiles(directory=str(resolved_static_dir), check_dir=False),
        name="static",
    )

    @fastapi_app.middleware("http")
    async def auth_gate_middleware(request: Request, call_next: Any) -> Any:
        if not is_auth_enabled():
            return await call_next(request)
        path = request.url.path
        if path in {"/login", "/logout", "/api/health", "/user-guide.pdf"}:
            return await call_next(request)
        if path == "/" and request.query_params.get("auth_handoff"):
            return await call_next(request)
        if _is_session_authenticated(request.cookies, request.headers):
            return await call_next(request)
        if path.startswith("/api/"):
            return JSONResponse(status_code=401, content={"detail": "Authentication required."})
        return RedirectResponse(url="/login", status_code=303)

    @fastapi_app.get("/user-guide.pdf", include_in_schema=False)
    async def serve_user_guide_pdf() -> Any:
        guide_path = Path(__file__).resolve().parent.parent / "docs" / "Meridian_User_Guide.pdf"
        if not guide_path.exists():
            return JSONResponse(status_code=404, content={"detail": "User guide PDF not found."})
        return FileResponse(guide_path, media_type="application/pdf", filename="Meridian_User_Guide.pdf")

    @fastapi_app.get("/login", include_in_schema=False)
    async def login_page() -> HTMLResponse:
        return HTMLResponse(
            _render_login_html(),
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    @fastapi_app.post("/login", include_in_schema=False)
    async def login_submit(request: Request) -> Any:
        from urllib.parse import parse_qs

        no_store_headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        content_length_raw = request.headers.get("content-length")
        if content_length_raw:
            try:
                if int(content_length_raw) > _MAX_LOGIN_BODY_BYTES:
                    return HTMLResponse(
                        _render_login_html("Request body too large."),
                        status_code=413,
                        headers=no_store_headers,
                    )
            except ValueError:
                pass
        chunks: List[bytes] = []
        total_bytes = 0
        async for chunk in request.stream():
            total_bytes += len(chunk)
            if total_bytes > _MAX_LOGIN_BODY_BYTES:
                return HTMLResponse(
                    _render_login_html("Request body too large."),
                    status_code=413,
                    headers=no_store_headers,
                )
            chunks.append(chunk)
        raw_body = b"".join(chunks).decode("utf-8", errors="replace")
        form = parse_qs(raw_body, keep_blank_values=True)
        username = (form.get("username", [""])[0] or "").strip()
        password = form.get("password", [""])[0] or ""
        client_host = request.client.host if request.client else "unknown"
        ok, err = authenticate_user(username, password, client_key=client_host)
        if not ok:
            return HTMLResponse(
                _render_login_html(err or "Invalid User ID or password."),
                status_code=401,
                headers=no_store_headers,
            )
        token = create_session_token(username, ttl_seconds=43200, purpose="session")
        resp = RedirectResponse(url="/", status_code=303, headers=no_store_headers)
        resp.set_cookie(
            key=AUTH_COOKIE_NAME,
            value=token,
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
            path="/",
            max_age=43200,
        )
        return resp

    @fastapi_app.post("/logout", include_in_schema=False)
    async def logout_submit(request: Request) -> RedirectResponse:
        resp = RedirectResponse(url="/login", status_code=303, headers={"Cache-Control": "no-store"})
        resp.delete_cookie(
            AUTH_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
        )
        return resp

    @fastapi_app.get("/", include_in_schema=False)
    async def serve_index(request: Request, auth_handoff: Optional[str] = Query(default=None)) -> Any:
        if is_auth_enabled() and auth_handoff:
            no_store_headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
            handoff_user = verify_session_token(auth_handoff, expected_purpose="handoff")
            if handoff_user and handoff_user in parse_auth_users():
                session_tok = create_session_token(handoff_user, ttl_seconds=43200, purpose="session")
                resp = RedirectResponse(url="/", status_code=303, headers=no_store_headers)
                resp.set_cookie(
                    key=AUTH_COOKIE_NAME,
                    value=session_tok,
                    httponly=True,
                    samesite="lax",
                    secure=_is_https_request(request),
                    path="/",
                    max_age=43200,
                )
                return resp
            return RedirectResponse(url="/login", status_code=303, headers=no_store_headers)
        index_path = resolved_static_dir / "index.html"
        if not index_path.exists():
            return JSONResponse(
                status_code=404,
                content={"detail": "Terminal UI index.html not found."},
            )
        return FileResponse(index_path)

    @fastapi_app.get("/api/health")
    async def api_health() -> Dict[str, Any]:
        hub_status = hub.status()
        cache_stats = dict(shared_cache.stats())
        if is_auth_enabled():
            cache_stats.pop("db_path", None)
        return {
            "status": "ok",
            **hub_status,
            "cache": cache_stats,
        }

    @fastapi_app.get("/api/bars/{symbol:path}")
    async def api_bars(
        symbol: str,
        timeframe: str = Query(default="1D"),
        limit: int = Query(default=300, ge=1, le=2000),
        sim: bool = Query(default=False),
    ) -> Dict[str, Any]:
        sym = normalize_symbol(symbol)
        payload = await hub.get_bars(sym, timeframe=timeframe, limit=limit, sim=sim)
        overlays = desk.get_symbol_overlays(sym)
        return {
            "symbol": payload["symbol"],
            "timeframe": payload["timeframe"],
            "bars": payload["bars"],
            "overlays": _to_jsonable(overlays),
            "warnings": payload.get("warnings", []),
            "source": payload.get("source", "alpaca"),
        }

    @fastapi_app.get("/api/desk/state")
    async def api_desk_state() -> Dict[str, Any]:
        return _to_jsonable(desk.get_desk_state())

    @fastapi_app.get("/api/financials/{symbol:path}")
    async def api_financials(symbol: str) -> Any:
        sym = normalize_symbol(symbol)
        result = await _call_maybe_async(edgar.get_financials, sym)
        return _to_jsonable(result)

    @fastapi_app.get("/api/filings/{symbol:path}/items")
    async def api_filing_items(
        symbol: str,
        accession_no: str = Query(..., min_length=1),
    ) -> Any:
        sym = normalize_symbol(symbol)
        if hasattr(edgar, "get_filing_items"):
            result = await _call_maybe_async(edgar.get_filing_items, sym, accession_no)
            return _to_jsonable(result)
        filings_res = _to_jsonable(await _call_maybe_async(edgar.get_filings, sym))
        for item in filings_res.get("filings", []):
            if str(item.get("accession_no", "")) == accession_no:
                return {
                    "symbol": sym,
                    "accession_no": accession_no,
                    "form": item.get("form", ""),
                    "filing_date": item.get("filing_date", ""),
                    "url": item.get("url", ""),
                    "item_1a": item.get("item_1a"),
                    "item_7": item.get("item_7"),
                    "warnings": filings_res.get("warnings", []),
                    "source": filings_res.get("source", "edgartools"),
                }
        raise HTTPException(
            status_code=404,
            detail=f"Filing {_sanitize_error_msg(accession_no, 80)} not found for {sym}",
        )

    @fastapi_app.get("/api/filings/{symbol:path}")
    async def api_filings(
        symbol: str,
        include_text: bool = Query(default=False),
        limit: int = Query(default=12, ge=1, le=40),
    ) -> Any:
        sym = normalize_symbol(symbol)
        kwargs: Dict[str, Any] = {}
        try:
            sig = inspect.signature(edgar.get_filings)
            if "extract_items" in sig.parameters:
                kwargs["extract_items"] = bool(include_text)
            elif "include_items" in sig.parameters:
                kwargs["include_items"] = bool(include_text)
            if "limit" in sig.parameters and limit != 12:
                kwargs["limit"] = limit
        except (TypeError, ValueError):
            pass
        result = await _call_maybe_async(edgar.get_filings, sym, **kwargs)
        return _to_jsonable(result)

    @fastapi_app.get("/api/news/{symbol:path}")
    async def api_news(
        symbol: str,
        limit: int = Query(default=20, ge=1, le=100),
    ) -> Dict[str, Any]:
        sym = normalize_symbol(symbol)
        warnings: List[str] = []

        tasks = [
            _call_maybe_async(alpaca.get_news, sym, limit=limit),
            _call_maybe_async(finnhub.get_company_bundle, sym),
        ]
        if multi_news is not None:
            tasks.append(_call_maybe_async(multi_news.get_rss_news, sym, limit=limit))
        if massive is not None:
            tasks.append(_call_maybe_async(massive.get_news, sym, limit=limit))

        results = await asyncio.gather(*tasks, return_exceptions=True)
        alpaca_res = results[0]
        finnhub_res = results[1]
        idx = 2
        rss_res = results[idx] if multi_news is not None and len(results) > idx else None
        if multi_news is not None:
            idx += 1
        massive_res = results[idx] if massive is not None and len(results) > idx else None

        alpaca_items: List[Dict[str, Any]] = []
        if isinstance(alpaca_res, Exception):
            warnings.append(f"Alpaca news unavailable: {_sanitize_error_msg(alpaca_res)}")
        elif isinstance(alpaca_res, tuple):
            items, w = alpaca_res
            alpaca_items = _to_jsonable(items)
            warnings.extend(_sanitize_error_msg(msg) for msg in (w or []))
        elif isinstance(alpaca_res, dict):
            alpaca_items = _to_jsonable(alpaca_res.get("news", alpaca_res.get("items", [])))
            warnings.extend(_sanitize_error_msg(msg) for msg in alpaca_res.get("warnings", []))
        elif isinstance(alpaca_res, list):
            alpaca_items = _to_jsonable(alpaca_res)

        bundle: Dict[str, Any] = {}
        if isinstance(finnhub_res, Exception):
            warnings.append(f"Finnhub unavailable: {_sanitize_error_msg(finnhub_res)}")
        elif isinstance(finnhub_res, dict):
            bundle = _to_jsonable(finnhub_res)
            warnings.extend(_sanitize_error_msg(msg) for msg in bundle.get("warnings", []))

        rss_items: List[Dict[str, Any]] = []
        rss_sources_used: List[str] = []
        if isinstance(rss_res, Exception):
            warnings.append(f"RSS news unavailable: {_sanitize_error_msg(rss_res)}")
        elif isinstance(rss_res, dict):
            rss_items = _to_jsonable(rss_res.get("items", []))
            rss_sources_used = list(rss_res.get("sources_used", []))
            warnings.extend(_sanitize_error_msg(msg) for msg in rss_res.get("warnings", []))

        massive_items: List[Dict[str, Any]] = []
        if isinstance(massive_res, Exception):
            warnings.append(f"Massive news unavailable: {_sanitize_error_msg(massive_res)}")
        elif isinstance(massive_res, dict):
            massive_items = _to_jsonable(massive_res.get("items", []))
            warnings.extend(_sanitize_error_msg(msg) for msg in massive_res.get("warnings", []))

        finnhub_items = _to_jsonable(bundle.get("news", []))
        tagged_alpaca: List[Dict[str, Any]] = []
        for item in alpaca_items:
            if isinstance(item, dict):
                tagged = dict(item)
                tagged.setdefault("provider", "Alpaca News")
                tagged_alpaca.append(tagged)
        tagged_finnhub: List[Dict[str, Any]] = []
        for item in finnhub_items:
            if isinstance(item, dict):
                tagged = dict(item)
                tagged.setdefault("provider", "Finnhub")
                tagged_finnhub.append(tagged)
        tagged_rss: List[Dict[str, Any]] = []
        for item in rss_items:
            if isinstance(item, dict):
                tagged = dict(item)
                tagged.setdefault("provider", tagged.get("source") or "RSS")
                tagged_rss.append(tagged)
        tagged_massive: List[Dict[str, Any]] = []
        for item in massive_items:
            if isinstance(item, dict):
                tagged = dict(item)
                tagged.setdefault("provider", "Massive")
                tagged_massive.append(tagged)

        seen_keys: set[str] = set()
        merged_news: List[Dict[str, Any]] = []
        for item in [*tagged_alpaca, *tagged_finnhub, *tagged_massive, *tagged_rss]:
            norm_title = " ".join(str(item.get("headline") or item.get("title") or "").lower().split())
            item_url = str(item.get("url") or "").strip()
            item_id = str(item.get("id") or "").strip()
            keys = [k for k in (f"t:{norm_title}" if norm_title else "", f"u:{item_url}" if item_url else "") if k]
            if not keys and item_id:
                keys = [f"i:{item_id}"]
            if any(k in seen_keys for k in keys):
                continue
            seen_keys.update(keys)
            merged_news.append(item)

        merged_news.sort(key=lambda x: str(x.get("published_at", "")), reverse=True)

        alpaca_enabled = (
            bool(alpaca_res.get("enabled"))
            if isinstance(alpaca_res, dict)
            else bool(getattr(cfg, "has_alpaca_keys", False)) or bool(tagged_alpaca)
        )
        finnhub_enabled = bool(
            bundle.get("enabled", bool(getattr(cfg, "finnhub_api_key", "")))
        )
        sources_used: List[str] = []
        if tagged_alpaca:
            sources_used.append("Alpaca News")
        if tagged_finnhub:
            sources_used.append("Finnhub")
        if tagged_massive:
            sources_used.append("Massive")
        for rs in rss_sources_used:
            if rs not in sources_used:
                sources_used.append(rs)

        massive_enabled = bool(massive is not None and getattr(cfg, "has_massive_key", False))
        eps_list = bundle.get("eps_surprises", bundle.get("earnings_surprises", []))
        return {
            "symbol": sym,
            "news": merged_news[:limit],
            "insider_transactions": bundle.get("insider_transactions", []),
            "eps_surprises": eps_list,
            "earnings_surprises": eps_list,
            "recommendations": bundle.get("recommendations", []),
            "alpaca_enabled": alpaca_enabled,
            "finnhub_enabled": finnhub_enabled,
            "massive_enabled": massive_enabled,
            "sources_used": sources_used,
            "providers": {
                "alpaca": alpaca_enabled,
                "finnhub": finnhub_enabled,
                "massive": massive_enabled,
                "google_news": "Google News" in rss_sources_used,
                "yahoo_finance": "Yahoo Finance" in rss_sources_used,
            },
            "warnings": warnings,
        }

    @fastapi_app.get("/api/dividends/{symbol:path}")
    async def api_dividends(
        symbol: str,
        limit: int = Query(default=12, ge=1, le=100),
    ) -> Any:
        sym = normalize_symbol(symbol)
        if massive is None:
            return {
                "symbol": sym,
                "dividends": [],
                "warnings": ["Massive API key not configured (MASSIVE_API_KEY)"],
                "enabled": False,
                "source": "massive",
            }
        result = await _call_maybe_async(massive.get_dividends, sym, limit=limit)
        return _to_jsonable(result)

    @fastapi_app.get("/api/macro")
    async def api_macro() -> Any:
        snapshot = await _call_maybe_async(fred.get_macro_snapshot)
        return _to_jsonable(snapshot)

    # IMPORTANT: /run MUST be registered before GET /api/research/{symbol:path}
    @fastapi_app.post("/api/research/{symbol:path}/run")
    async def api_run_research(
        symbol: str,
        request: Request,
        offline: Optional[bool] = Query(default=None),
    ) -> Dict[str, Any]:
        _require_api_token(request)
        sym = normalize_symbol(symbol)
        content_length_raw = request.headers.get("content-length")
        if content_length_raw:
            try:
                if int(content_length_raw) > _MAX_RESEARCH_BODY_BYTES:
                    raise HTTPException(status_code=413, detail="Request body too large (max 16 KB).")
            except ValueError:
                pass
        body_offline: Optional[bool] = None
        chunks: List[bytes] = []
        total_bytes = 0
        async for chunk in request.stream():
            total_bytes += len(chunk)
            if total_bytes > _MAX_RESEARCH_BODY_BYTES:
                raise HTTPException(status_code=413, detail="Request body too large (max 16 KB).")
            chunks.append(chunk)
        raw_body = b"".join(chunks)
        if raw_body:
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
                if isinstance(parsed, dict) and "offline" in parsed:
                    body_offline = bool(parsed["offline"])
            except Exception as exc:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid JSON body: {_sanitize_error_msg(exc)}",
                ) from exc

        use_offline = (
            body_offline
            if body_offline is not None
            else (offline if offline is not None else False)
        )

        sec_context: Optional[Dict[str, Any]] = None
        news_context: Optional[Dict[str, Any]] = None
        if not use_offline:
            fin_res, news_res, finnhub_res = await asyncio.gather(
                _call_maybe_async(edgar.get_financials, sym),
                _call_maybe_async(alpaca.get_news, sym, limit=10),
                _call_maybe_async(finnhub.get_company_bundle, sym, news_limit=10),
                return_exceptions=True,
            )
            if not isinstance(fin_res, Exception):
                sec_context = _to_jsonable(fin_res) if isinstance(fin_res, dict) else {"statements": _to_jsonable(fin_res)}
            merged_articles: List[Any] = []
            if not isinstance(news_res, Exception):
                raw_news = news_res[0] if isinstance(news_res, tuple) else news_res
                raw_json = _to_jsonable(raw_news)
                if isinstance(raw_json, dict):
                    merged_articles.extend(raw_json.get("items") or raw_json.get("news") or [])
                elif isinstance(raw_json, list):
                    merged_articles.extend(raw_json)
            fh_bundle = _to_jsonable(finnhub_res) if not isinstance(finnhub_res, Exception) and isinstance(finnhub_res, dict) else {}
            if fh_bundle.get("news"):
                merged_articles.extend(fh_bundle.get("news", []))
            if merged_articles or fh_bundle:
                news_context = {
                    "news": merged_articles,
                    "eps_surprises": fh_bundle.get("eps_surprises", []),
                    "recommendations": fh_bundle.get("recommendations", []),
                    "insider_transactions": fh_bundle.get("insider_transactions", []),
                }
        else:
            cached_fin = (
                shared_cache.get(f"edgar:financials:{sym}:annual:4")
                or shared_cache.get(f"edgar:financials:{sym}")
            )
            cached_filings = (
                shared_cache.get(f"edgar:filings:{sym}:10-K,10-Q,8-K,DEF 14A:12:0")
                or shared_cache.get(f"edgar:filings:{sym}:10-K,10-Q,8-K,DEF 14A:12:1")
            )
            if isinstance(cached_fin, dict):
                sec_context = dict(cached_fin)
            if isinstance(cached_filings, dict) and cached_filings.get("filings"):
                sec_context = dict(sec_context or {})
                sec_context["filings"] = cached_filings.get("filings", [])

            cached_alpaca_news = shared_cache.get(f"alpaca:news:{sym}:20")
            cached_fh_bundle = shared_cache.get(f"finnhub:bundle:{sym}:20")
            cached_articles: List[Any] = []
            if isinstance(cached_alpaca_news, dict):
                cached_articles.extend(cached_alpaca_news.get("items") or [])
            if isinstance(cached_fh_bundle, dict):
                cached_articles.extend(cached_fh_bundle.get("news") or [])
            if cached_articles or isinstance(cached_fh_bundle, dict):
                fh_dict = cached_fh_bundle if isinstance(cached_fh_bundle, dict) else {}
                news_context = {
                    "news": cached_articles,
                    "eps_surprises": fh_dict.get("eps_surprises", []),
                    "recommendations": fh_dict.get("recommendations", []),
                    "insider_transactions": fh_dict.get("insider_transactions", []),
                }

        signal = await research.run_research(
            sym,
            offline=use_offline,
            sec_context=sec_context,
            news_context=news_context,
        )
        return {
            "symbol": sym,
            "signal": _to_jsonable(signal),
        }

    @fastapi_app.get("/api/research/{symbol:path}")
    async def api_get_research(
        symbol: str,
        limit: int = Query(default=20, ge=1, le=100),
    ) -> Dict[str, Any]:
        sym = normalize_symbol(symbol)
        latest = research.get_latest_signal(sym)
        history = research.get_signal_history(sym, limit=limit)
        return {
            "symbol": sym,
            "latest": _to_jsonable(latest),
            "history": _to_jsonable(history),
        }

    # ---------------------------------------------------------------------
    # INDIAN MARKET & ZERODHA KITE ROUTES (READ-ONLY + DRY-RUN ONLY)
    # ---------------------------------------------------------------------
    @fastapi_app.get("/api/india/status")
    async def api_india_status() -> Dict[str, Any]:
        status_payload = await _call_sync_or_async(india_service.status)
        result = dict(status_payload) if isinstance(status_payload, dict) else {"status": status_payload}
        result.setdefault("default_watchlist", list(INDIA_DEFAULT_WATCHLIST))
        result.setdefault("exchanges", list(INDIA_EXCHANGES))
        return _to_jsonable(result)

    @fastapi_app.get("/api/india/search")
    async def api_india_search(
        q: str = Query(default=""),
        exchange: Optional[str] = Query(default="NSE"),
        limit: int = Query(default=20, ge=1, le=100),
    ) -> Dict[str, Any]:
        exch_filter = exchange.strip().upper() if exchange and exchange.strip() else None
        results = await _call_sync_or_async(
            india_service.search_instruments,
            q,
            exchange=exch_filter,
            limit=limit,
        )
        rows = list(results) if isinstance(results, list) else []
        return {
            "query": q,
            "exchange": exch_filter,
            "count": len(rows),
            "results": _to_jsonable(rows),
        }

    @fastapi_app.get("/api/india/quote/{symbol:path}")
    async def api_india_quote(symbol: str) -> Dict[str, Any]:
        clean = str(symbol or "").strip()
        if not clean:
            raise HTTPException(status_code=400, detail="Symbol must not be empty.")
        quote = await _call_sync_or_async(india_service.get_quote, clean)
        return _to_jsonable(quote)

    @fastapi_app.get("/api/india/bars/{symbol:path}")
    async def api_india_bars(
        symbol: str,
        timeframe: str = Query(default="1D"),
        days: int = Query(default=180, ge=1, le=3650),
        limit: Optional[int] = Query(default=None, ge=1, le=5000),
    ) -> Dict[str, Any]:
        clean = str(symbol or "").strip()
        if not clean:
            raise HTTPException(status_code=400, detail="Symbol must not be empty.")
        effective_limit = limit if limit is not None else (
            days if timeframe.strip().upper() == "1D" else max(60, min(days * 25, 2000))
        )
        try:
            payload = await _call_maybe_async(
                kite_prov.get_bars,
                clean,
                timeframe=timeframe,
                limit=effective_limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_sanitize_error_msg(exc)) from exc

        result = dict(payload) if isinstance(payload, dict) else {"bars": []}
        result["days"] = days
        return _to_jsonable(result)

    @fastapi_app.get("/api/india/option-chain/{underlying:path}")
    async def api_india_option_chain(
        underlying: str,
        expiry: Optional[str] = Query(default=None),
        strikes: int = Query(default=10, ge=1, le=50),
    ) -> Dict[str, Any]:
        clean = str(underlying or "").strip()
        if not clean:
            raise HTTPException(status_code=400, detail="Underlying must not be empty.")
        chain = await _call_sync_or_async(
            india_service.get_option_chain,
            clean,
            expiry=expiry,
            strikes=strikes,
        )
        return _to_jsonable(chain)

    @fastapi_app.post("/api/india/order-preview")
    async def api_india_order_preview(payload: IndiaOrderPreviewRequest, request: Request) -> Dict[str, Any]:
        _require_api_token(request)
        raw_sym = (payload.tradingsymbol or payload.symbol or "").strip().upper()
        if not raw_sym:
            raise HTTPException(status_code=400, detail="tradingsymbol or symbol is required.")

        if ":" in raw_sym:
            exch_part, tsym_part = raw_sym.split(":", 1)
            exchange = exch_part.strip() or (payload.exchange or "NSE").strip().upper()
            tradingsymbol = tsym_part.strip()
        else:
            exchange = (payload.exchange or "NSE").strip().upper()
            tradingsymbol = raw_sym

        if exchange not in _ALLOWED_INDIA_EXCHANGES:
            raise HTTPException(status_code=400, detail=f"Invalid exchange: {_sanitize_error_msg(exchange, 40)}")
        if not tradingsymbol or not _TRADINGSYMBOL_RE.match(tradingsymbol):
            raise HTTPException(status_code=400, detail="Invalid tradingsymbol format.")

        side = (payload.transaction_type or payload.side or "BUY").strip().upper()
        if side not in {"BUY", "SELL"}:
            raise HTTPException(status_code=400, detail=f"Invalid transaction_type: {_sanitize_error_msg(side, 20)}")

        otype = payload.order_type.strip().upper()
        if otype not in {"MARKET", "LIMIT", "SL", "SL-M"}:
            raise HTTPException(status_code=400, detail=f"Invalid order_type: {_sanitize_error_msg(otype, 20)}")

        product = payload.product.strip().upper()
        if product not in _ALLOWED_INDIA_PRODUCTS:
            raise HTTPException(status_code=400, detail=f"Invalid product: {_sanitize_error_msg(product, 20)}")
        validity = payload.validity.strip().upper()
        if validity not in _ALLOWED_INDIA_VALIDITIES:
            raise HTTPException(status_code=400, detail=f"Invalid validity: {_sanitize_error_msg(validity, 20)}")
        variety = payload.variety.strip().lower()
        if variety not in _ALLOWED_INDIA_VARIETIES:
            raise HTTPException(status_code=400, detail=f"Invalid variety: {_sanitize_error_msg(variety, 20)}")
        if payload.tag is not None and not _TAG_RE.match(payload.tag):
            raise HTTPException(status_code=400, detail="Invalid tag format.")
        if payload.price is not None and (not math.isfinite(payload.price) or payload.price <= 0):
            raise HTTPException(status_code=400, detail="price must be a finite number greater than 0.")
        if payload.trigger_price is not None and (
            not math.isfinite(payload.trigger_price) or payload.trigger_price <= 0
        ):
            raise HTTPException(status_code=400, detail="trigger_price must be a finite number greater than 0.")
        kite_sym = to_kite_symbol(f"{exchange}:{tradingsymbol}")

        warnings: List[str] = []
        if payload.confirm:
            warnings.append("Live --confirm is forbidden on /api/india/order-preview; forced dry-run only.")

        status_info = await _call_sync_or_async(india_service.status)
        session_active = bool(isinstance(status_info, dict) and status_info.get("session_active"))

        ref_price = float(payload.price) if payload.price is not None and payload.price > 0 else 0.0
        if ref_price <= 0:
            try:
                q = await _call_sync_or_async(india_service.get_quote, kite_sym)
                if isinstance(q, dict) and float(q.get("last_price") or 0.0) > 0:
                    ref_price = float(q["last_price"])
            except Exception:
                ref_price = 0.0

        est_value = round(ref_price * payload.quantity, 2)
        order_spec: Dict[str, Any] = {
            "exchange": exchange,
            "tradingsymbol": tradingsymbol,
            "transaction_type": side,
            "variety": variety,
            "product": product,
            "order_type": otype,
            "quantity": payload.quantity,
            "validity": validity,
        }
        if payload.price is not None:
            order_spec["price"] = float(payload.price)
        if payload.trigger_price is not None:
            order_spec["trigger_price"] = float(payload.trigger_price)

        if session_active:
            try:
                preview_res = await _call_sync_or_async(
                    kite_cli.preview_order,
                    exchange=exchange,
                    tradingsymbol=tradingsymbol,
                    transaction_type=side,
                    order_type=otype,
                    quantity=payload.quantity,
                    product=product,
                    price=payload.price,
                    trigger_price=payload.trigger_price,
                    validity=validity,
                    variety=variety,
                    market_protection=payload.market_protection,
                    tag=payload.tag,
                )
                margins_res: Any = {}
                charges_res: Any = {}
                try:
                    margins_res = await _call_sync_or_async(kite_cli.calculate_order_margins, [order_spec])
                except Exception as exc:
                    warnings.append(f"Margin calculation unavailable: {_sanitize_error_msg(exc)}")
                try:
                    charges_res = await _call_sync_or_async(kite_cli.calculate_order_charges, [order_spec])
                except Exception as exc:
                    warnings.append(f"Charges calculation unavailable: {_sanitize_error_msg(exc)}")

                fallback_charges = _estimate_indian_statutory_charges(
                    exchange=exchange,
                    tradingsymbol=tradingsymbol,
                    transaction_type=side,
                    product=product,
                    quantity=payload.quantity,
                    price=ref_price,
                )
                margin_summary = (
                    margins_res[0]
                    if isinstance(margins_res, list) and margins_res
                    else (margins_res if isinstance(margins_res, dict) else {"total": est_value})
                )
                charge_summary = (
                    charges_res[0]
                    if isinstance(charges_res, list) and charges_res
                    else (charges_res if isinstance(charges_res, dict) and charges_res else fallback_charges)
                )
                return _to_jsonable(
                    {
                        "ok": True,
                        "dry_run": True,
                        "submitted": False,
                        "needs_login": False,
                        "mode": "kite_dry_run",
                        "symbol": kite_sym,
                        "exchange": exchange,
                        "tradingsymbol": tradingsymbol,
                        "transaction_type": side,
                        "order_type": otype,
                        "quantity": payload.quantity,
                        "product": product,
                        "price": payload.price,
                        "trigger_price": payload.trigger_price,
                        "validity": validity,
                        "variety": variety,
                        "estimated_value_inr": est_value,
                        "preview": preview_res,
                        "margin": margin_summary,
                        "charges": charge_summary,
                        "warnings": warnings,
                    }
                )
            except KiteCLIError as exc:
                warnings.append(
                    f"Kite CLI dry-run fallback ({exc.error_type}): {_sanitize_error_msg(exc.message)}"
                )
            except Exception as exc:
                warnings.append(f"Kite CLI dry-run fallback: {_sanitize_error_msg(exc)}")

        if not session_active:
            warnings.append("Kite session inactive — showing offline dry-run preview & estimated Indian statutory charges. Run `kite auth login` for live Kite margin/brokerage preview.")

        fallback_charges = _estimate_indian_statutory_charges(
            exchange=exchange,
            tradingsymbol=tradingsymbol,
            transaction_type=side,
            product=product,
            quantity=payload.quantity,
            price=ref_price,
        )
        return _to_jsonable(
            {
                "ok": True,
                "dry_run": True,
                "submitted": False,
                "needs_login": True,
                "mode": "offline_dry_run_estimate",
                "symbol": kite_sym,
                "exchange": exchange,
                "tradingsymbol": tradingsymbol,
                "transaction_type": side,
                "order_type": otype,
                "quantity": payload.quantity,
                "product": product,
                "price": payload.price,
                "trigger_price": payload.trigger_price,
                "validity": validity,
                "variety": variety,
                "estimated_value_inr": est_value,
                "preview": {"dry_run": True, "order": order_spec},
                "margin": {"total": est_value},
                "charges": fallback_charges,
                "warnings": warnings,
            }
        )

    # ---------------------------------------------------------------------
    # NYSE OPENING & CLOSING AUCTION ORDER IMBALANCE ROUTES
    # ---------------------------------------------------------------------
    @fastapi_app.get("/api/nyse/imbalance/clock")
    async def api_nyse_imbalance_clock() -> Dict[str, Any]:
        clock = get_nyse_auction_clock()
        if massive is not None and getattr(cfg, "has_massive_key", False):
            cache_key = "massive:marketstatus:now"
            live_status = shared_cache.get(cache_key)
            if not isinstance(live_status, dict):
                try:
                    get_json_fn = getattr(massive, "_get_json", None)
                    if callable(get_json_fn):
                        raw = await asyncio.wait_for(
                            _call_maybe_async(get_json_fn, "/v1/marketstatus/now"),
                            timeout=3.0,
                        )
                        if isinstance(raw, dict) and raw:
                            exchanges = raw.get("exchanges") if isinstance(raw.get("exchanges"), dict) else {}
                            live_status = {
                                "nyse_exchange": exchanges.get("nyse"),
                                "market": raw.get("market"),
                                "early_hours": raw.get("earlyHours"),
                                "after_hours": raw.get("afterHours"),
                                "server_time": raw.get("serverTime"),
                            }
                            shared_cache.set(cache_key, live_status, ttl_seconds=15)
                except Exception as exc:
                    logger.debug("Optional Massive marketstatus lookup failed: %s", exc)
                    live_status = None
            if isinstance(live_status, dict):
                clock["live_massive_status"] = live_status
        return _to_jsonable(clock)

    @fastapi_app.get("/api/nyse/imbalance/snapshot")
    async def api_nyse_imbalance_snapshot(
        auction_type: str = Query("CLOSE"),
        symbols: Optional[str] = Query(None),
        sim: bool = Query(False),
        limit: int = Query(50, ge=1, le=200),
    ) -> Dict[str, Any]:
        sym_list: Optional[List[str]] = None
        if symbols is not None and symbols.strip():
            sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
        try:
            result = await _call_sync_or_async(
                nyse_imbalance.get_snapshot,
                auction_type=auction_type,
                symbols=sym_list,
                sim=bool(sim),
                limit=limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _to_jsonable(result)

    @fastapi_app.get("/api/nyse/imbalance/history/{symbol}")
    async def api_nyse_imbalance_history(
        symbol: str,
        auction_type: str = Query("CLOSE"),
        sim: bool = Query(False),
        limit: int = Query(60, ge=1, le=200),
    ) -> Dict[str, Any]:
        clean = str(symbol or "").strip().upper()
        if not clean:
            raise HTTPException(status_code=400, detail="Symbol must not be empty.")
        try:
            result = await _call_sync_or_async(
                nyse_imbalance.get_history,
                clean,
                auction_type=auction_type,
                sim=bool(sim),
                limit=limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _to_jsonable(result)

    @fastapi_app.post("/api/nyse/imbalance/ingest")
    async def api_nyse_imbalance_ingest(payload: NYSEImbalanceIngestRequest) -> Dict[str, Any]:
        has_csv = payload.csv_text is not None and bool(payload.csv_text.strip())
        has_rows = payload.rows is not None
        if not has_csv and not has_rows:
            raise HTTPException(
                status_code=400,
                detail="Either non-empty csv_text or rows must be provided.",
            )
        source = (payload.source or "user_upload").strip() or "user_upload"
        try:
            if has_csv:
                result = await _call_sync_or_async(
                    nyse_imbalance.ingest_csv,
                    payload.csv_text or "",
                    default_source=source,
                )
            else:
                result = await _call_sync_or_async(
                    nyse_imbalance.ingest_rows,
                    payload.rows or [],
                    default_source=source,
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ingested": int(result.get("ingested_count", 0)),
            "symbols": list(result.get("symbols", [])),
            "warnings": list(result.get("warnings", [])),
            "data_source": source,
        }

    @fastapi_app.post("/api/nyse/imbalance/simulate-clearing")
    async def api_nyse_imbalance_simulate_clearing(payload: NYSEClearingSimRequest) -> Dict[str, Any]:
        try:
            result = compute_auction_clearing_price(
                orders=payload.orders,
                reference_price=payload.reference_price,
                lower_collar=payload.lower_collar,
                upper_collar=payload.upper_collar,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _to_jsonable(result)

    @fastapi_app.get("/api/network/related/{symbol}")
    async def api_network_related(
        symbol: str,
        depth: int = Query(1, ge=1, le=2),
        max_peers: int = Query(10, ge=1, le=25),
        enrich: bool = Query(False),
        check_mutual: bool = Query(True),
    ) -> Dict[str, Any]:
        clean = str(symbol or "").strip().upper()
        if not clean:
            raise HTTPException(status_code=400, detail="Symbol must not be empty.")
        result = await related_service.get_network(
            symbol=clean,
            depth=depth,
            max_peers=max_peers,
            enrich=enrich,
            check_mutual=check_mutual,
        )
        return result.model_dump() if hasattr(result, "model_dump") else _to_jsonable(result)

    @fastapi_app.websocket("/ws/market")
    async def ws_market(
        websocket: WebSocket,
        sim: int = Query(default=0),
        token: Optional[str] = Query(default=None),
    ) -> None:
        origin = websocket.headers.get("origin")
        if not _is_allowed_ws_origin(origin):
            await websocket.close(code=1008)
            return
        if is_auth_enabled():
            if not _is_session_authenticated(websocket.cookies, websocket.headers, query_token=token):
                await websocket.close(code=1008)
                return
        elif not _is_authorized_token(websocket.headers, query_token=token):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        sim_flag = bool(sim) or bool(getattr(cfg, "sim_mode", False))
        client_id = await hub.register_client(websocket, sim=sim_flag)
        try:
            while True:
                raw_msg = await websocket.receive_text()
                if len(raw_msg.encode("utf-8")) > _MAX_WS_MESSAGE_BYTES:
                    await websocket.send_json({"type": "error", "detail": "Message too large (max 8 KB)"})
                    continue
                try:
                    msg = json.loads(raw_msg)
                except json.JSONDecodeError:
                    await websocket.send_json({"type": "error", "detail": "Invalid JSON message"})
                    continue

                if not isinstance(msg, dict):
                    continue

                action = str(msg.get("action", "")).lower()
                symbols = msg.get("symbols") or []
                if isinstance(symbols, str):
                    symbols = [symbols]
                if not isinstance(symbols, list):
                    await websocket.send_json({"type": "error", "detail": "symbols must be a list"})
                    continue
                if len(symbols) > _MAX_WS_SYMBOLS:
                    await websocket.send_json(
                        {"type": "error", "detail": f"Too many symbols (max {_MAX_WS_SYMBOLS})"}
                    )
                    continue
                timeframe = str(msg.get("timeframe", "1m"))

                if action == "subscribe":
                    subscribed = await hub.subscribe(client_id, symbols, timeframe=timeframe)
                    await websocket.send_json(
                        {
                            "type": "subscribed",
                            "symbols": subscribed,
                            "timeframe": timeframe,
                            "sim_mode": hub.sim_mode,
                        }
                    )
                elif action == "unsubscribe":
                    removed = await hub.unsubscribe(client_id, symbols)
                    await websocket.send_json(
                        {
                            "type": "unsubscribed",
                            "symbols": removed,
                        }
                    )
                elif action == "ping":
                    await websocket.send_json({"type": "pong"})
        except WebSocketDisconnect:
            pass
        finally:
            await hub.unregister_client(client_id)

    return fastapi_app


app = create_app()
