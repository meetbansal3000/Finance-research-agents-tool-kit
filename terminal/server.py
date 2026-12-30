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
from pydantic import BaseModel, Field

from terminal.cache import SQLiteTTLCache
from terminal.config import TerminalConfig, get_config
from terminal.desk_bridge import DeskBridge
from terminal.market_hub import MarketHub, normalize_symbol
from terminal.providers.alpaca_feed import AlpacaMarketProvider
from terminal.providers.edgar_provider import EdgarProvider
from terminal.providers.finnhub_feed import FinnhubProvider
from terminal.providers.fred_provider import FredProvider
from terminal.providers.kite_feed import KiteMarketProvider
from terminal.research_bridge import ResearchBridge
from tools.india_market import (
    INDIA_DEFAULT_WATCHLIST,
    INDIA_EXCHANGES,
    HybridIndiaMarketService,
    to_kite_symbol,
)
from tools.kite_cli_client import KiteCLIClient, KiteCLIError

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

    exchange: str = Field(default="NSE")
    tradingsymbol: Optional[str] = Field(default=None)
    symbol: Optional[str] = Field(default=None)
    transaction_type: Optional[str] = Field(default=None)
    side: Optional[str] = Field(default=None)
    order_type: str = Field(default="LIMIT")
    quantity: int = Field(default=1, ge=1)
    product: str = Field(default="CNC")
    price: Optional[float] = Field(default=None)
    trigger_price: Optional[float] = Field(default=None)
    validity: str = Field(default="DAY")
    variety: str = Field(default="regular")
    market_protection: Optional[int] = Field(default=None)
    tag: Optional[str] = Field(default=None)
    confirm: bool = Field(default=False, description="Ignored: preview endpoint is strictly dry-run.")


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
    static_dir: Optional[Path] = None,
    india_market_service: Optional[HybridIndiaMarketService] = None,
    kite_provider: Optional[KiteMarketProvider] = None,
    kite_client: Optional[KiteCLIClient] = None,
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

    kite_cli = kite_client or getattr(india_market_service, "kite_client", None) or KiteCLIClient()
    india_service = india_market_service or HybridIndiaMarketService(kite_client=kite_cli)
    kite_prov = kite_provider or KiteMarketProvider(
        market_service=india_service,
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
    fastapi_app.state.kite_client = kite_cli
    fastapi_app.state.india_market_service = india_service
    fastapi_app.state.kite_provider = kite_prov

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
            raise HTTPException(status_code=400, detail=str(exc)) from exc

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
    async def api_india_order_preview(payload: IndiaOrderPreviewRequest) -> Dict[str, Any]:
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

        if not tradingsymbol:
            raise HTTPException(status_code=400, detail="tradingsymbol must not be empty.")

        side = (payload.transaction_type or payload.side or "BUY").strip().upper()
        if side not in {"BUY", "SELL"}:
            raise HTTPException(status_code=400, detail=f"Invalid transaction_type: {side}")

        otype = payload.order_type.strip().upper()
        if otype not in {"MARKET", "LIMIT", "SL", "SL-M"}:
            raise HTTPException(status_code=400, detail=f"Invalid order_type: {otype}")

        product = payload.product.strip().upper()
        validity = payload.validity.strip().upper()
        variety = payload.variety.strip().lower()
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
                    warnings.append(f"Margin calculation unavailable: {exc}")
                try:
                    charges_res = await _call_sync_or_async(kite_cli.calculate_order_charges, [order_spec])
                except Exception as exc:
                    warnings.append(f"Charges calculation unavailable: {exc}")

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
                warnings.append(f"Kite CLI dry-run fallback ({exc.error_type}): {exc.message}")
            except Exception as exc:
                warnings.append(f"Kite CLI dry-run fallback: {exc}")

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
