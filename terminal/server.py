"""FastAPI backend server and WebSocket market stream for Meridian Terminal."""

from __future__ import annotations

import asyncio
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

    hub = market_hub or MarketHub(
        config=cfg,
        cache=shared_cache,
        alpaca_provider=alpaca,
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
            for prov in (finnhub, edgar, fred):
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

    @fastapi_app.get("/api/filings/{symbol:path}")
    async def api_filings(symbol: str) -> Any:
        sym = normalize_symbol(symbol)
        result = await _call_maybe_async(edgar.get_filings, sym)
        return _to_jsonable(result)

    @fastapi_app.get("/api/news/{symbol:path}")
    async def api_news(
        symbol: str,
        limit: int = Query(default=20, ge=1, le=100),
    ) -> Dict[str, Any]:
        sym = normalize_symbol(symbol)
        warnings: List[str] = []

        alpaca_res, finnhub_res = await asyncio.gather(
            _call_maybe_async(alpaca.get_news, sym, limit=limit),
            _call_maybe_async(finnhub.get_company_bundle, sym),
            return_exceptions=True,
        )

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

        finnhub_items = _to_jsonable(bundle.get("news", []))
        seen_keys: set[str] = set()
        merged_news: List[Dict[str, Any]] = []
        for item in [*alpaca_items, *finnhub_items]:
            if not isinstance(item, dict):
                continue
            dedup_key = str(item.get("url") or item.get("id") or item.get("headline") or "")
            if dedup_key and dedup_key in seen_keys:
                continue
            if dedup_key:
                seen_keys.add(dedup_key)
            merged_news.append(item)

        merged_news.sort(key=lambda x: str(x.get("published_at", "")), reverse=True)

        eps_list = bundle.get("eps_surprises", bundle.get("earnings_surprises", []))
        return {
            "symbol": sym,
            "news": merged_news[:limit],
            "insider_transactions": bundle.get("insider_transactions", []),
            "eps_surprises": eps_list,
            "earnings_surprises": eps_list,
            "recommendations": bundle.get("recommendations", []),
            "finnhub_enabled": bool(
                bundle.get("enabled", bool(getattr(cfg, "finnhub_api_key", "")))
            ),
            "warnings": warnings,
        }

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
            fin_res, news_res = await asyncio.gather(
                _call_maybe_async(edgar.get_financials, sym),
                _call_maybe_async(alpaca.get_news, sym, limit=10),
                return_exceptions=True,
            )
            if not isinstance(fin_res, Exception):
                sec_context = _to_jsonable(fin_res) if isinstance(fin_res, dict) else {"statements": _to_jsonable(fin_res)}
            if not isinstance(news_res, Exception):
                news_context = {"news": _to_jsonable(news_res[0] if isinstance(news_res, tuple) else news_res)}
        else:
            cached_fin = (
                shared_cache.get(f"edgar:financials:{sym}:annual:4")
                or shared_cache.get(f"edgar:financials:{sym}")
            )
            if isinstance(cached_fin, dict):
                sec_context = cached_fin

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
