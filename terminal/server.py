"""FastAPI backend server and WebSocket market stream for Meridian Terminal."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from terminal.cache import SQLiteTTLCache
from terminal.config import TerminalConfig, get_config
from terminal.desk_bridge import DeskBridge
from terminal.market_hub import MarketHub, normalize_symbol
from terminal.providers.alpaca_feed import AlpacaMarketProvider
from terminal.providers.edgar_provider import EdgarProvider
from terminal.providers.finnhub_feed import FinnhubProvider
from terminal.providers.fred_provider import FredProvider
from terminal.providers.massive_feed import MassiveProvider
from terminal.providers.multi_news import MultiSourceNewsProvider
from terminal.research_bridge import ResearchBridge

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"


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

    resolved_static_dir = Path(static_dir) if static_dir is not None else STATIC_DIR

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI):
        await hub.start()
        try:
            yield
        finally:
            await hub.stop()
            for prov in (finnhub, edgar, fred, massive, multi_news):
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

    fastapi_app.mount(
        "/static",
        StaticFiles(directory=str(resolved_static_dir), check_dir=False),
        name="static",
    )

    @fastapi_app.get("/", include_in_schema=False)
    async def serve_index() -> Any:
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
        cache_stats = shared_cache.stats()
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
        raise HTTPException(status_code=404, detail=f"Filing {accession_no} not found for {sym}")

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
            warnings.append(f"Alpaca news unavailable: {alpaca_res}")
        elif isinstance(alpaca_res, tuple):
            items, w = alpaca_res
            alpaca_items = _to_jsonable(items)
            warnings.extend(w or [])
        elif isinstance(alpaca_res, dict):
            alpaca_items = _to_jsonable(alpaca_res.get("news", alpaca_res.get("items", [])))
            warnings.extend(alpaca_res.get("warnings", []))
        elif isinstance(alpaca_res, list):
            alpaca_items = _to_jsonable(alpaca_res)

        bundle: Dict[str, Any] = {}
        if isinstance(finnhub_res, Exception):
            warnings.append(f"Finnhub unavailable: {finnhub_res}")
        elif isinstance(finnhub_res, dict):
            bundle = _to_jsonable(finnhub_res)
            warnings.extend(bundle.get("warnings", []))

        rss_items: List[Dict[str, Any]] = []
        rss_sources_used: List[str] = []
        if isinstance(rss_res, Exception):
            warnings.append(f"RSS news unavailable: {rss_res}")
        elif isinstance(rss_res, dict):
            rss_items = _to_jsonable(rss_res.get("items", []))
            rss_sources_used = list(rss_res.get("sources_used", []))
            warnings.extend(rss_res.get("warnings", []))

        massive_items: List[Dict[str, Any]] = []
        if isinstance(massive_res, Exception):
            warnings.append(f"Massive news unavailable: {massive_res}")
        elif isinstance(massive_res, dict):
            massive_items = _to_jsonable(massive_res.get("items", []))
            warnings.extend(massive_res.get("warnings", []))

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
        sym = normalize_symbol(symbol)
        body_offline: Optional[bool] = None
        raw_body = await request.body()
        if raw_body:
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
                if isinstance(parsed, dict) and "offline" in parsed:
                    body_offline = bool(parsed["offline"])
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}") from exc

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

    @fastapi_app.websocket("/ws/market")
    async def ws_market(websocket: WebSocket, sim: int = Query(default=0)) -> None:
        await websocket.accept()
        sim_flag = bool(sim) or bool(getattr(cfg, "sim_mode", False))
        client_id = await hub.register_client(websocket, sim=sim_flag)
        try:
            while True:
                raw_msg = await websocket.receive_text()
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
