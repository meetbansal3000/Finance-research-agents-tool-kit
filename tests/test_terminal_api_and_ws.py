"""Offline FastAPI TestClient, WebSocket lifecycle, static UI v5 API, and read-only DeskBridge tests."""

from __future__ import annotations

import ast
import builtins
import hashlib
import json
from pathlib import Path
from typing import Any, Dict

from fastapi.testclient import TestClient

from terminal.cache import SQLiteTTLCache
from terminal.config import DEFAULT_DEEP_RESEARCHER_URL, DEFAULT_TERMINAL_PORT, TerminalConfig, get_config
from terminal.desk_bridge import DeskBridge
from terminal.market_hub import MarketHub
from terminal.providers.base import MacroSnapshot, NewsItem
from terminal.research_bridge import ResearchBridge
from terminal.server import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent
TERMINAL_DIR = REPO_ROOT / "terminal"


class _StubAlpacaProvider:
    async def get_bars(self, symbol: str, timeframe: str = "1D", limit: int = 300) -> Dict[str, Any]:
        return {"symbol": symbol, "timeframe": timeframe, "bars": [], "warnings": [], "source": "alpaca"}

    async def get_news(self, symbol: str, limit: int = 20) -> Dict[str, Any]:
        return {
            "symbol": symbol,
            "items": [
                NewsItem(
                    id="alp-1",
                    headline=f"{symbol} beats estimates on resilient services growth",
                    summary="Quarterly highlights.",
                    source="alpaca",
                    url="https://example.local/alp-1",
                    published_at="2026-12-23T18:00:00Z",
                    symbols=[symbol],
                )
            ],
            "warnings": [],
            "enabled": True,
            "source": "alpaca",
        }


class _StubFinnhubProvider:
    async def get_company_bundle(self, symbol: str, news_limit: int = 20) -> Dict[str, Any]:
        return {
            "symbol": symbol,
            "enabled": True,
            "news": [
                NewsItem(
                    id="finn-1",
                    headline=f"{symbol} announces share repurchase expansion",
                    summary="Buyback authorized.",
                    source="finnhub",
                    url="https://example.local/finn-1",
                    published_at="2026-12-23T17:00:00Z",
                    symbols=[symbol],
                )
            ],
            "insider_transactions": [{"name": "Jane Doe", "change": 2500, "transaction_code": "P"}],
            "eps_surprises": [{"period": "2026-09-30", "actual": 1.68, "estimate": 1.60, "surprise_percent": 5.0}],
            "recommendations": [{"period": "2026-12-01", "strong_buy": 20, "buy": 12, "hold": 6, "sell": 1, "strong_sell": 0}],
            "warnings": [],
            "source": "finnhub",
        }


class _StubEdgarProvider:
    async def get_financials(self, symbol: str, period: str = "annual", periods: int = 4) -> Dict[str, Any]:
        return {
            "symbol": symbol,
            "cik": "0000320193",
            "company_name": "Apple Inc.",
            "period": period,
            "statements": {
                "income": {
                    "symbol": symbol,
                    "statement_type": "income",
                    "columns": ["2024", "2025"],
                    "rows": [{"label": "Total Revenue", "2024": 391000, "2025": 430100}],
                },
                "balance_sheet": {"symbol": symbol, "statement_type": "balance_sheet", "columns": ["2025"], "rows": []},
                "cash_flow": {"symbol": symbol, "statement_type": "cash_flow", "columns": ["2025"], "rows": []},
            },
            "margins": {"2025": {"gross_margin_pct": 47.0, "operating_margin_pct": 32.0, "net_margin_pct": 25.0}},
            "yoy_growth": {"2025": {"revenue_yoy_pct": 10.0}},
            "warnings": [],
            "source": "edgartools",
        }

    async def get_filings(self, symbol: str, forms=None, limit: int = 12) -> Dict[str, Any]:
        return {
            "symbol": symbol,
            "cik": "0000320193",
            "company_name": "Apple Inc.",
            "filings": [
                {
                    "accession_no": "0000320193-25-000079",
                    "form": "10-K",
                    "filing_date": "2025-11-01",
                    "description": "Annual Report",
                    "url": "https://www.sec.gov/Archives/0000320193-25-000079",
                    "item_1a": "Supply chain and macroeconomic risk factors.",
                    "item_7": "Services and hardware margin expansion commentary.",
                }
            ],
            "warnings": [],
            "source": "edgartools",
        }


class _StubFredProvider:
    async def get_macro_snapshot(self, days: int = 90) -> MacroSnapshot:
        return MacroSnapshot(
            as_of="2026-12-24",
            yield_curve=[
                {"series_id": "DGS3MO", "tenor": "3M", "maturity_years": 0.25, "rate": 4.40, "date": "2026-12-24"},
                {"series_id": "DGS10", "tenor": "10Y", "maturity_years": 10.0, "rate": 4.55, "date": "2026-12-24"},
            ],
            t10y2y=0.22,
            vix=15.4,
            dgs3mo=4.40,
            fed_funds=4.33,
            history=[{"date": "2026-12-24", "dgs3mo": 4.40, "vix": 15.4, "t10y2y": 0.22}],
            warnings=[],
        )


def _write_sample_portfolio(path: Path) -> str:
    payload = {
        "initial_cash": 100000.0,
        "cash_balance": 65000.0,
        "total_equity": 102500.0,
        "total_unrealized_pnl": 2500.0,
        "total_realized_pnl": 400.0,
        "currency_symbol": "$",
        "positions": [
            {
                "position_id": "pos-spy-1",
                "symbol": "SPY",
                "side": "BUY",
                "quantity": 50,
                "entry_price": 580.0,
                "current_price": 590.0,
                "stop_loss_price": 565.0,
                "take_profit_price": 620.0,
                "asset_class": "Equities",
            },
            {
                "position_id": "pos-btc-1",
                "symbol": "BTC-USD",
                "side": "BUY",
                "quantity": 0.1,
                "entry_price": 92000.0,
                "current_price": 95000.0,
                "stop_loss_price": 88000.0,
                "take_profit_price": 105000.0,
                "asset_class": "Crypto",
            },
        ],
        "open_orders": [],
        "closed_trades": [
            {
                "symbol": "AAPL",
                "side": "BUY",
                "entry_price": 210.0,
                "exit_price": 218.0,
                "realized_pnl": 400.0,
                "closed_at": "2026-12-20T15:00:00Z",
                "exit_reason": "TAKE_PROFIT",
            }
        ],
        "brokerage_events": [],
    }
    raw = json.dumps(payload, indent=2)
    raw_bytes = raw.encode("utf-8")
    path.write_bytes(raw_bytes)
    return hashlib.sha256(raw_bytes).hexdigest()


def _build_test_app(tmp_path: Path, portfolio_file: Path):
    cfg = TerminalConfig(
        cache_db=tmp_path / "api_test.db",
        alpaca_api_key="",
        alpaca_secret_key="",
        finnhub_api_key="",
        fred_api_key="",
        sim_mode=True,
        portfolio_file=portfolio_file,
    )
    cache = SQLiteTTLCache(cfg.cache_db)
    alpaca = _StubAlpacaProvider()
    hub = MarketHub(config=cfg, cache=cache, alpaca_provider=alpaca, sim_interval=0.03)
    desk = DeskBridge(portfolio_file=portfolio_file, watchlist_file=tmp_path / "missing_watchlist.json")
    research = ResearchBridge(db_path=cfg.cache_db)

    app = create_app(
        config=cfg,
        cache=cache,
        market_hub=hub,
        desk_bridge=desk,
        research_bridge=research,
        edgar_provider=_StubEdgarProvider(),
        finnhub_provider=_StubFinnhubProvider(),
        fred_provider=_StubFredProvider(),
        alpaca_provider=alpaca,
    )
    return app, cache


def test_all_rest_api_routes_and_static_assets(tmp_path: Path):
    portfolio_file = tmp_path / "paper_portfolio.json"
    before_hash = _write_sample_portfolio(portfolio_file)
    app, cache = _build_test_app(tmp_path, portfolio_file)

    try:
        with TestClient(app) as client:
            # 1. Health
            r = client.get("/api/health")
            assert r.status_code == 200
            h = r.json()
            assert h["status"] == "ok"
            assert h["sim_mode"] is True
            assert "cache" in h

            # 2. Equity bars + Desk overlays
            r = client.get("/api/bars/SPY", params={"timeframe": "1D", "limit": 25, "sim": "true"})
            assert r.status_code == 200
            b_spy = r.json()
            assert b_spy["symbol"] == "SPY"
            assert b_spy["source"] == "sim"
            assert len(b_spy["bars"]) == 25
            overlay_kinds = {ov["kind"] for ov in b_spy["overlays"]}
            assert overlay_kinds == {"entry", "stop_loss", "take_profit"}

            # 3. Crypto bars with slash in path ({symbol:path}) + BTC-USD overlay match
            r = client.get("/api/bars/BTC/USD", params={"timeframe": "1h", "limit": 15, "sim": "true"})
            assert r.status_code == 200
            b_btc = r.json()
            assert b_btc["symbol"] == "BTC/USD"
            assert len(b_btc["bars"]) == 15
            assert len(b_btc["overlays"]) == 3

            # 4. Desk state (read-only)
            r = client.get("/api/desk/state")
            assert r.status_code == 200
            desk_data = r.json()
            assert desk_data["portfolio_exists"] is True
            assert desk_data["equity"] == 102500.0
            assert len(desk_data["positions"]) == 2
            assert "BTC/USD" in desk_data["watchlist"]
            assert "SPY" in desk_data["watchlist"]

            # 5. Financials
            r = client.get("/api/financials/AAPL")
            assert r.status_code == 200
            fin = r.json()
            assert fin["symbol"] == "AAPL"
            assert fin["margins"]["2025"]["operating_margin_pct"] == 32.0

            # 6. Filings
            r = client.get("/api/filings/AAPL")
            assert r.status_code == 200
            fil = r.json()
            assert fil["symbol"] == "AAPL"
            assert len(fil["filings"]) == 1
            assert fil["filings"][0]["form"] == "10-K"

            # 7. News (merged Alpaca + Finnhub bundle)
            r = client.get("/api/news/AAPL")
            assert r.status_code == 200
            news = r.json()
            assert news["symbol"] == "AAPL"
            assert len(news["news"]) == 2
            assert len(news["eps_surprises"]) == 1
            assert len(news["recommendations"]) == 1
            assert len(news["insider_transactions"]) == 1
            assert news["finnhub_enabled"] is True

            # 8. Macro
            r = client.get("/api/macro")
            assert r.status_code == 200
            macro = r.json()
            assert macro["as_of"] == "2026-12-24"
            assert macro["t10y2y"] == 0.22
            assert len(macro["yield_curve"]) == 2

            # 9. Research POST /run + GET /api/research/{symbol}
            r_post = client.post("/api/research/AAPL/run", json={"offline": True})
            assert r_post.status_code == 200
            sig = r_post.json()["signal"]
            assert sig["ticker"] == "AAPL"
            assert -1.0 <= sig["conviction_score"] <= 1.0
            assert len(sig["ledger_hash"]) == 64

            r_get = client.get("/api/research/AAPL")
            assert r_get.status_code == 200
            res_hist = r_get.json()
            assert res_hist["latest"]["ledger_hash"] == sig["ledger_hash"]
            assert len(res_hist["history"]) == 1

            # 10. Static HTML / CSS / JS serving
            r_idx = client.get("/")
            assert r_idx.status_code == 200
            assert "lightweight-charts@5" in r_idx.text

            r_css = client.get("/static/terminal.css")
            assert r_css.status_code == 200
            assert "#0b0e14" in r_css.text

            r_js = client.get("/static/app.js")
            assert r_js.status_code == 200
            assert "CandlestickSeries" in r_js.text
    finally:
        cache.close()

    # Verify portfolio file bytes were NEVER modified
    after_hash = hashlib.sha256(portfolio_file.read_bytes()).hexdigest()
    assert after_hash == before_hash


def test_ws_market_subscribe_receive_unsubscribe_lifecycle_sim(tmp_path: Path):
    portfolio_file = tmp_path / "paper_portfolio.json"
    _write_sample_portfolio(portfolio_file)
    app, cache = _build_test_app(tmp_path, portfolio_file)

    try:
        with TestClient(app) as client:
            with client.websocket_connect("/ws/market?sim=1") as ws:
                ws.send_json({"action": "subscribe", "symbols": ["SPY", "BTC/USD"], "timeframe": "1m"})
                ack = ws.receive_json()
                assert ack["type"] == "subscribed"
                assert set(ack["symbols"]) == {"SPY", "BTC/USD"}
                assert ack["sim_mode"] is True

                seen_types = set()
                for _ in range(10):
                    frame = ws.receive_json()
                    seen_types.add(frame.get("type"))
                    if {"tick", "bar"}.issubset(seen_types):
                        break
                assert {"tick", "bar"}.issubset(seen_types)

                ws.send_json({"action": "unsubscribe", "symbols": ["BTC/USD"]})
                unsub_ack = None
                for _ in range(25):
                    frame = ws.receive_json()
                    if frame.get("type") == "unsubscribed":
                        unsub_ack = frame
                        break
                assert unsub_ack is not None
                assert unsub_ack["symbols"] == ["BTC/USD"]

                ws.send_json({"action": "ping"})
                pong_seen = False
                for _ in range(25):
                    frame = ws.receive_json()
                    if frame.get("type") == "pong":
                        pong_seen = True
                        break
                assert pong_seen is True
    finally:
        cache.close()


def test_app_js_uses_lightweight_charts_v5_api_only():
    app_js_path = TERMINAL_DIR / "static" / "app.js"
    assert app_js_path.is_file(), f"Missing {app_js_path}"
    src = app_js_path.read_text(encoding="utf-8")

    # v5 series APIs required
    assert "CandlestickSeries" in src
    assert "HistogramSeries" in src
    assert "LineSeries" in src
    assert "addSeries(" in src

    # Deprecated v4 series APIs strictly forbidden
    assert "addCandlestickSeries" not in src
    assert "addHistogramSeries" not in src
    assert "addLineSeries" not in src


def test_zero_streamlit_imports_in_terminal_package():
    py_files = sorted(TERMINAL_DIR.rglob("*.py"))
    assert len(py_files) > 0
    offenders = []
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "streamlit" or alias.name.startswith("streamlit."):
                        offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "streamlit" or mod.startswith("streamlit."):
                    offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}")
    assert offenders == [], f"Forbidden streamlit import(s) found in terminal/: {offenders}"


def test_config_port_8080_and_deep_researcher_defaults(monkeypatch):
    for key in ("MERIDIAN_TERMINAL_PORT", "TERMINAL_PORT", "MERIDIAN_DEEP_RESEARCHER_URL", "DEEP_RESEARCHER_SERVER_URL"):
        monkeypatch.delenv(key, raising=False)

    assert DEFAULT_TERMINAL_PORT == 8080
    assert DEFAULT_DEEP_RESEARCHER_URL == "http://127.0.0.1:8000"
    cfg_default = get_config()
    assert cfg_default.port == 8080
    assert cfg_default.deep_researcher_url == "http://127.0.0.1:8000"
    assert TerminalConfig().port == 8080

    monkeypatch.setenv("MERIDIAN_TERMINAL_PORT", "8088")
    monkeypatch.setenv("MERIDIAN_DEEP_RESEARCHER_URL", "http://127.0.0.1:8001/")
    cfg_env = get_config()
    assert cfg_env.port == 8088
    assert cfg_env.deep_researcher_url == "http://127.0.0.1:8001"

    app_js = (TERMINAL_DIR / "static" / "app.js").read_text(encoding="utf-8")
    assert "${proto}//${window.location.host}/ws/market" in app_js
    assert ":8000" not in app_js


def test_desk_bridge_strictly_read_only_never_creates_or_mutates_portfolio(tmp_path: Path):
    # 1. Missing portfolio file & missing parent directory: MUST NOT create either
    missing_dir = tmp_path / "nonexistent_journal"
    missing_file = missing_dir / "paper_portfolio.json"
    bridge_missing = DeskBridge(portfolio_file=missing_file, watchlist_file=tmp_path / "no_wl.json")
    state = bridge_missing.get_desk_state()
    assert state["portfolio_exists"] is False
    assert not missing_file.exists()
    assert not missing_dir.exists()
    assert bridge_missing.get_symbol_overlays("SPY") == []
    assert not missing_file.exists()

    # 2. Existing portfolio file: exact bytes & SHA-256 unchanged after reads
    existing_file = tmp_path / "paper_portfolio.json"
    original_hash = _write_sample_portfolio(existing_file)
    original_mtime = existing_file.stat().st_mtime_ns

    bridge_existing = DeskBridge(portfolio_file=existing_file, watchlist_file=tmp_path / "no_wl.json")
    s1 = bridge_existing.get_desk_state()
    overlays = bridge_existing.get_symbol_overlays("SPY")
    assert s1["portfolio_exists"] is True
    assert len(overlays) == 3

    assert hashlib.sha256(existing_file.read_bytes()).hexdigest() == original_hash
    assert existing_file.stat().st_mtime_ns == original_mtime

    # 3. Static AST guard: desk_bridge.py must never call open(..., 'w'/'a'/'x') or write_text/write_bytes
    desk_src = (TERMINAL_DIR / "desk_bridge.py").read_text(encoding="utf-8")
    tree = ast.parse(desk_src, filename="terminal/desk_bridge.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"write_text", "write_bytes", "mkdir", "touch", "unlink"}
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
            if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                mode = str(node.args[1].value)
                assert not any(flag in mode for flag in ("w", "a", "x", "+"))


def test_desk_bridge_readonly_retries_transient_json_and_os_errors(tmp_path: Path, monkeypatch):
    portfolio_file = tmp_path / "paper_portfolio.json"
    original_hash = _write_sample_portfolio(portfolio_file)

    sleep_calls: list[float] = []
    monkeypatch.setattr("terminal.desk_bridge.time.sleep", lambda sec: sleep_calls.append(sec))

    real_open = builtins.open
    attempts = {"count": 0}

    def flaky_open(file, mode="r", *args, **kwargs):
        if Path(str(file)).resolve() == portfolio_file.resolve():
            assert mode == "r"
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise OSError("transient lock while daemon writes")
            if attempts["count"] == 2:
                # Simulate truncated JSON mid-write using an in-memory StringIO
                import io
                return io.StringIO('{"total_equity": 1000')
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky_open)

    bridge = DeskBridge(portfolio_file=portfolio_file, watchlist_file=tmp_path / "no_wl.json")
    state = bridge.get_desk_state()
    assert state["portfolio_exists"] is True
    assert state["equity"] == 102500.0
    assert attempts["count"] == 3
    assert sleep_calls == [0.05, 0.05]
    assert hashlib.sha256(portfolio_file.read_bytes()).hexdigest() == original_hash

    # Persistent failure exhausts 3 retries (4 total attempts) and returns safe fallback
    sleep_calls.clear()
    always_bad_attempts = {"count": 0}

    def always_corrupt_open(file, mode="r", *args, **kwargs):
        if Path(str(file)).resolve() == portfolio_file.resolve():
            assert mode == "r"
            always_bad_attempts["count"] += 1
            import io
            return io.StringIO("{corrupt")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", always_corrupt_open)
    fallback_state = bridge.get_desk_state()
    assert fallback_state["portfolio_exists"] is False
    assert always_bad_attempts["count"] == 4
    assert sleep_calls == [0.05, 0.05, 0.05]


def test_terminal_ux_endpoints_timeframes_fast_filings_multi_news_and_frontend_guards(tmp_path: Path):
    portfolio_file = tmp_path / "paper_portfolio.json"
    _write_sample_portfolio(portfolio_file)

    class _FastTrackingEdgarStub(_StubEdgarProvider):
        def __init__(self) -> None:
            self.calls = []

        async def get_filings(self, symbol: str, forms=None, limit: int = 12, extract_items: bool = True) -> Dict[str, Any]:
            self.calls.append((symbol, extract_items))
            res = await super().get_filings(symbol, forms=forms, limit=limit)
            if not extract_items:
                for row in res["filings"]:
                    row["item_1a"] = None
                    row["item_7"] = None
            return res

        async def get_filing_items(self, symbol: str, accession_no: str) -> Dict[str, Any]:
            return {
                "symbol": symbol,
                "accession_no": accession_no,
                "form": "10-K",
                "filing_date": "2025-11-01",
                "url": f"https://www.sec.gov/Archives/{accession_no}",
                "item_1a": "On-demand Item 1A risk disclosure.",
                "item_7": "On-demand Item 7 MD&A commentary.",
                "warnings": [],
                "source": "edgartools",
            }

    class _StubMultiNewsProvider:
        async def get_rss_news(self, symbol: str, limit: int = 20) -> Dict[str, Any]:
            return {
                "symbol": symbol,
                "items": [
                    {
                        "id": "gnews-1",
                        "headline": f"{symbol} beats estimates on resilient services growth",  # duplicate of Alpaca
                        "summary": "Duplicate headline across providers.",
                        "source": "Google News (Reuters)",
                        "provider": "Google News",
                        "url": "https://news.google.com/dup",
                        "published_at": "2026-12-23T18:05:00Z",
                        "symbols": [symbol],
                    },
                    {
                        "id": "yfin-1",
                        "headline": f"{symbol} institutional analyst preview",
                        "summary": "Yahoo Finance item.",
                        "source": "Yahoo Finance",
                        "provider": "Yahoo Finance",
                        "url": "https://finance.yahoo.com/news/preview",
                        "published_at": "2026-12-23T19:00:00Z",
                        "symbols": [symbol],
                    },
                ],
                "sources_used": ["Google News", "Yahoo Finance"],
                "warnings": [],
            }

    cfg = TerminalConfig(
        cache_db=tmp_path / "ux_api.db",
        alpaca_api_key="",
        alpaca_secret_key="",
        sim_mode=True,
        portfolio_file=portfolio_file,
    )
    cache = SQLiteTTLCache(cfg.cache_db)
    edgar_stub = _FastTrackingEdgarStub()
    app = create_app(
        config=cfg,
        cache=cache,
        market_hub=MarketHub(config=cfg, cache=cache, alpaca_provider=_StubAlpacaProvider(), sim_interval=0.05),
        desk_bridge=DeskBridge(portfolio_file=portfolio_file, watchlist_file=tmp_path / "missing.json"),
        research_bridge=ResearchBridge(db_path=cfg.cache_db),
        edgar_provider=edgar_stub,
        finnhub_provider=_StubFinnhubProvider(),
        fred_provider=_StubFredProvider(),
        alpaca_provider=_StubAlpacaProvider(),
        multi_news_provider=_StubMultiNewsProvider(),
    )

    try:
        with TestClient(app) as client:
            # 1. Extended timeframes on /api/bars/{symbol}
            for tf in ("1W", "1M", "3M", "6M", "ALL"):
                r = client.get(f"/api/bars/NVDA?timeframe={tf}&sim=true")
                assert r.status_code == 200
                payload = r.json()
                assert payload["timeframe"] == tf
                assert len(payload["bars"]) > 0

            # 2. Fast filings listing defaults to extract_items=False + on-demand /items
            r_fast = client.get("/api/filings/NVDA")
            assert r_fast.status_code == 200
            assert edgar_stub.calls[-1] == ("NVDA", False)
            assert r_fast.json()["filings"][0]["item_1a"] is None

            r_items = client.get("/api/filings/NVDA/items", params={"accession_no": "0000320193-25-000079"})
            assert r_items.status_code == 200
            assert "On-demand Item 1A" in r_items.json()["item_1a"]

            # 3. Multi-source news deduplication & ordering
            r_news = client.get("/api/news/NVDA")
            assert r_news.status_code == 200
            news_json = r_news.json()
            assert set(news_json["sources_used"]) == {"Alpaca News", "Finnhub", "Google News", "Yahoo Finance"}
            # 4 items minus 1 duplicate headline = 3 unique headlines, newest first (Yahoo Finance 19:00Z first)
            assert len(news_json["news"]) == 3
            assert news_json["news"][0]["provider"] == "Yahoo Finance"

            # 4. Static HTML/JS assertions for all 4 UX fixes
            idx_html = client.get("/").text
            for tf in ("1m", "5m", "15m", "1h", "1D", "1W", "1M", "3M", "6M", "ALL"):
                assert f'data-tf="{tf}"' in idx_html
            assert "ai-run-live-btn" in idx_html
            assert "ai-run-offline-btn" in idx_html
            assert "ai-ticker-select" in idx_html

            app_js = client.get("/static/app.js").text
            assert "bars[bars.length - 2].close" in app_js
            assert "updateQuote(sym, lastBar.close, firstBar.open)" not in app_js
            assert "seedWatchlistQuotes" in app_js
    finally:
        cache.close()
