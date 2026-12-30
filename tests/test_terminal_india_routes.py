"""FastAPI TestClient tests for Meridian Terminal /api/india/* routes and Kite TUI UI."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from terminal.cache import SQLiteTTLCache
from terminal.config import TerminalConfig
from terminal.desk_bridge import DeskBridge
from terminal.market_hub import MarketHub
from terminal.providers.base import OHLCVBar
from terminal.research_bridge import ResearchBridge
from terminal.server import create_app
from tests.test_terminal_api_and_ws import (
    _StubAlpacaProvider,
    _StubEdgarProvider,
    _StubFinnhubProvider,
    _StubFredProvider,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
TERMINAL_DIR = REPO_ROOT / "terminal"


class _StubIndiaMarketService:
    """Deterministic stub for HybridIndiaMarketService supporting Live vs Fallback."""

    def __init__(self, session_active: bool = False) -> None:
        self.session_active = session_active

    def status(self) -> Dict[str, Any]:
        return {
            "installed": True,
            "version": "0.10.1",
            "session_active": self.session_active,
            "mode": "Kite Live" if self.session_active else "yfinance 24/7 Fallback",
            "ist_market": {
                "is_open": True,
                "session": "REGULAR",
                "ist_time": "2026-12-29 11:30:00 IST",
            },
            "login_hint": None if self.session_active else "Run `kite auth login` in your terminal.",
        }

    def search_instruments(
        self,
        query: str,
        exchange: Optional[str] = "NSE",
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        catalog = [
            {
                "exchange": "NSE",
                "tradingsymbol": "RELIANCE",
                "name": "RELIANCE INDUSTRIES LTD",
                "instrument_token": "738561",
                "instrument_type": "EQ",
                "lot_size": 1,
                "tick_size": 0.05,
            },
            {
                "exchange": "NSE",
                "tradingsymbol": "INFY",
                "name": "INFOSYS LTD",
                "instrument_token": "408065",
                "instrument_type": "EQ",
                "lot_size": 1,
                "tick_size": 0.05,
            },
            {
                "exchange": "BSE",
                "tradingsymbol": "SENSEX",
                "name": "S&P BSE SENSEX",
                "instrument_token": "265",
                "instrument_type": "INDEX",
                "lot_size": 1,
                "tick_size": 0.05,
            },
        ]
        q = (query or "").strip().upper()
        ex = exchange.strip().upper() if exchange else None
        out = []
        for item in catalog:
            if ex and item["exchange"] != ex:
                continue
            if q and q not in f"{item['exchange']}:{item['tradingsymbol']} {item['name']}".upper():
                continue
            out.append(item)
        return out[:limit]

    def get_quote(self, symbol: str) -> Dict[str, Any]:
        if self.session_active:
            return {
                "symbol": symbol,
                "kite_symbol": "NSE:RELIANCE" if "RELIANCE" in symbol.upper() else symbol.upper(),
                "yf_symbol": "RELIANCE.NS",
                "last_price": 2915.50,
                "open": 2890.00,
                "high": 2925.00,
                "low": 2882.00,
                "prev_close": 2888.00,
                "change": 27.50,
                "change_pct": 0.9522,
                "volume": 4500000.0,
                "currency": "INR",
                "source": "kite",
                "depth": {
                    "buy": [
                        {"price": 2915.00, "quantity": 120, "orders": 3},
                        {"price": 2914.50, "quantity": 250, "orders": 5},
                        {"price": 2914.00, "quantity": 400, "orders": 8},
                        {"price": 2913.50, "quantity": 150, "orders": 2},
                        {"price": 2913.00, "quantity": 500, "orders": 10},
                    ],
                    "sell": [
                        {"price": 2915.50, "quantity": 100, "orders": 2},
                        {"price": 2916.00, "quantity": 300, "orders": 6},
                        {"price": 2916.50, "quantity": 450, "orders": 7},
                        {"price": 2917.00, "quantity": 200, "orders": 4},
                        {"price": 2917.50, "quantity": 600, "orders": 9},
                    ],
                },
                "timestamp": "2026-12-29T11:30:00+05:30",
            }
        return {
            "symbol": symbol,
            "kite_symbol": "NSE:RELIANCE" if "RELIANCE" in symbol.upper() else symbol.upper(),
            "yf_symbol": "RELIANCE.NS",
            "last_price": 2910.25,
            "open": 2890.00,
            "high": 2920.00,
            "low": 2880.00,
            "prev_close": 2888.00,
            "change": 22.25,
            "change_pct": 0.7704,
            "volume": 3800000.0,
            "currency": "INR",
            "source": "yfinance_india",
            "depth": {"buy": [], "sell": []},
            "timestamp": "2026-12-29T11:30:00+05:30",
        }

    def get_option_chain(
        self,
        underlying: str = "NIFTY",
        expiry: Optional[str] = None,
        strikes: int = 10,
    ) -> Dict[str, Any]:
        if not self.session_active:
            return {
                "ok": False,
                "needs_login": True,
                "hint": "Run `kite auth login` in your terminal for live NFO/BFO option chains.",
                "underlying": underlying.upper(),
            }
        return {
            "ok": True,
            "underlying": underlying.upper(),
            "expiry": expiry or "2026-12-31",
            "spot_price": 24350.0,
            "atm_strike": 24350,
            "pcr": 1.18,
            "source": "kite",
            "strikes": [
                {
                    "strike": 24300,
                    "ce": {"tradingsymbol": "NIFTY26DEC24300CE", "last_price": 145.5, "oi": 185000, "change_pct": 12.4},
                    "pe": {"tradingsymbol": "NIFTY26DEC24300PE", "last_price": 92.0, "oi": 240000, "change_pct": -8.1},
                },
                {
                    "strike": 24350,
                    "ce": {"tradingsymbol": "NIFTY26DEC24350CE", "last_price": 112.0, "oi": 220000, "change_pct": 6.2},
                    "pe": {"tradingsymbol": "NIFTY26DEC24350PE", "last_price": 108.5, "oi": 235000, "change_pct": -2.3},
                },
            ][:strikes],
        }


class _StubKiteMarketProvider:
    async def get_bars(self, symbol: str, timeframe: str = "1D", limit: int = 180) -> Dict[str, Any]:
        if timeframe not in {"1m", "5m", "15m", "1h", "1D"}:
            raise ValueError(f"Unsupported timeframe '{timeframe}'")
        return {
            "symbol": symbol.upper(),
            "timeframe": timeframe,
            "bars": [
                OHLCVBar(
                    time=1766966400,
                    open=4100.0,
                    high=4150.0,
                    low=4090.0,
                    close=4142.5,
                    volume=1200000.0,
                    symbol=symbol.upper(),
                    timeframe=timeframe,
                )
            ],
            "warnings": [],
            "source": "yfinance_india",
        }


def _build_india_test_app(tmp_path: Path, session_active: bool = False):
    cfg = TerminalConfig(
        cache_db=tmp_path / "india_routes_test.db",
        sim_mode=True,
        portfolio_file=tmp_path / "missing_portfolio.json",
    )
    cache = SQLiteTTLCache(cfg.cache_db)
    alpaca = _StubAlpacaProvider()
    hub = MarketHub(config=cfg, cache=cache, alpaca_provider=alpaca, sim_interval=0.05)
    desk = DeskBridge(portfolio_file=cfg.portfolio_file, watchlist_file=tmp_path / "missing_wl.json")
    research = ResearchBridge(db_path=cfg.cache_db)
    india_svc = _StubIndiaMarketService(session_active=session_active)
    kite_prov = _StubKiteMarketProvider()

    mock_kite_cli = MagicMock()
    mock_kite_cli.is_installed.return_value = True
    mock_kite_cli.preview_order.return_value = {
        "dry_run": True,
        "status": "PREVIEW_OK",
        "provenance_ledger_id": "LEDGER_TEST_001",
    }
    mock_kite_cli.calculate_order_margins.return_value = [{"total": 29155.0}]
    mock_kite_cli.calculate_order_charges.return_value = [
        {
            "brokerage": 0.0,
            "stt": 29.16,
            "exchange_txn": 0.87,
            "sebi": 0.03,
            "stamp_duty": 4.37,
            "gst": 0.16,
            "total": 34.59,
        }
    ]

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
        india_market_service=india_svc,
        kite_provider=kite_prov,
        kite_client=mock_kite_cli,
    )
    return app, cache, mock_kite_cli


def test_india_routes_offline_fallback_and_dry_run_safety(tmp_path: Path):
    app, cache, mock_kite_cli = _build_india_test_app(tmp_path, session_active=False)
    try:
        with TestClient(app) as client:
            # 1. Status (24/7 Fallback mode)
            r = client.get("/api/india/status")
            assert r.status_code == 200
            st = r.json()
            assert st["session_active"] is False
            assert "Fallback" in st["mode"]
            assert st["ist_market"]["session"] == "REGULAR"
            assert "NSE:RELIANCE" in st["default_watchlist"]

            # 2. Offline Instrument Search
            r = client.get("/api/india/search", params={"q": "INFY", "exchange": "NSE"})
            assert r.status_code == 200
            srch = r.json()
            assert srch["count"] == 1
            assert srch["results"][0]["tradingsymbol"] == "INFY"

            # Search all exchanges when exchange=""
            r_all = client.get("/api/india/search", params={"q": "SENSEX", "exchange": ""})
            assert r_all.status_code == 200
            assert r_all.json()["results"][0]["exchange"] == "BSE"

            # 3. Quote (yfinance 24/7 fallback)
            r_q = client.get("/api/india/quote/NSE:RELIANCE")
            assert r_q.status_code == 200
            q = r_q.json()
            assert q["currency"] == "INR"
            assert q["source"] == "yfinance_india"
            assert q["last_price"] == 2910.25
            assert q["depth"] == {"buy": [], "sell": []}

            # 4. Bars via KiteMarketProvider
            r_b = client.get("/api/india/bars/NSE:TCS", params={"timeframe": "1D", "days": 180})
            assert r_b.status_code == 200
            bars = r_b.json()
            assert bars["symbol"] == "NSE:TCS"
            assert bars["days"] == 180
            assert len(bars["bars"]) == 1
            assert bars["bars"][0]["close"] == 4142.5

            # Invalid timeframe -> 400
            r_bad_tf = client.get("/api/india/bars/NSE:TCS", params={"timeframe": "99X"})
            assert r_bad_tf.status_code == 400

            # 5. Option Chain when logged out -> clean login hint
            r_oc = client.get("/api/india/option-chain/NIFTY", params={"strikes": 10})
            assert r_oc.status_code == 200
            oc = r_oc.json()
            assert oc["ok"] is False
            assert oc["needs_login"] is True
            assert "kite auth login" in oc["hint"]

            # 6. Order Preview (Offline dry-run estimate, even if confirm=True is sent!)
            r_ord = client.post(
                "/api/india/order-preview",
                json={
                    "exchange": "NSE",
                    "tradingsymbol": "RELIANCE",
                    "transaction_type": "BUY",
                    "order_type": "LIMIT",
                    "quantity": 10,
                    "product": "CNC",
                    "price": 2900.0,
                    "confirm": True,
                },
            )
            assert r_ord.status_code == 200
            ord_res = r_ord.json()
            assert ord_res["ok"] is True
            assert ord_res["dry_run"] is True
            assert ord_res["submitted"] is False
            assert ord_res["mode"] == "offline_dry_run_estimate"
            assert ord_res["estimated_value_inr"] == 29000.0
            assert ord_res["charges"]["total"] > 0
            assert any("forbidden" in w.lower() for w in ord_res["warnings"])
            mock_kite_cli.submit_order.assert_not_called()
            mock_kite_cli.preview_order.assert_not_called()

            # Invalid side / order_type -> 400
            r_bad_ord = client.post(
                "/api/india/order-preview",
                json={"tradingsymbol": "RELIANCE", "transaction_type": "HOLD", "quantity": 1},
            )
            assert r_bad_ord.status_code == 400
    finally:
        cache.close()


def test_india_routes_live_kite_depth_option_chain_and_dry_run(tmp_path: Path):
    app, cache, mock_kite_cli = _build_india_test_app(tmp_path, session_active=True)
    try:
        with TestClient(app) as client:
            # 1. Status (Live Kite)
            r = client.get("/api/india/status")
            assert r.status_code == 200
            assert r.json()["session_active"] is True
            assert r.json()["mode"] == "Kite Live"

            # 2. Live Quote with 5-level Bid/Ask Depth
            r_q = client.get("/api/india/quote/NSE:RELIANCE")
            assert r_q.status_code == 200
            q = r_q.json()
            assert q["source"] == "kite"
            assert len(q["depth"]["buy"]) == 5
            assert len(q["depth"]["sell"]) == 5

            # 3. Live Option Chain + PCR
            r_oc = client.get("/api/india/option-chain/NIFTY", params={"strikes": 10})
            assert r_oc.status_code == 200
            oc = r_oc.json()
            assert oc["ok"] is True
            assert oc["pcr"] == 1.18
            assert len(oc["strikes"]) == 2

            # 4. Live Kite Dry-Run Order Preview (preview_order only, NEVER submit_order)
            r_ord = client.post(
                "/api/india/order-preview",
                json={
                    "symbol": "NSE:RELIANCE",
                    "side": "BUY",
                    "order_type": "LIMIT",
                    "quantity": 10,
                    "product": "CNC",
                    "price": 2915.5,
                    "confirm": True,
                },
            )
            assert r_ord.status_code == 200
            ord_res = r_ord.json()
            assert ord_res["ok"] is True
            assert ord_res["dry_run"] is True
            assert ord_res["submitted"] is False
            assert ord_res["mode"] == "kite_dry_run"
            assert ord_res["charges"]["total"] == 34.59
            assert ord_res["margin"]["total"] == 29155.0
            mock_kite_cli.preview_order.assert_called_once()
            mock_kite_cli.calculate_order_margins.assert_called_once()
            mock_kite_cli.calculate_order_charges.assert_called_once()
            mock_kite_cli.submit_order.assert_not_called()
    finally:
        cache.close()


def test_terminal_static_kite_tui_features_and_security_invariants(tmp_path: Path):
    app, cache, _ = _build_india_test_app(tmp_path, session_active=False)
    try:
        with TestClient(app) as client:
            idx_html = client.get("/").text
            for marker in (
                "region-toggle-btn",
                "india-status-pill",
                "cmd-palette",
                "india-panel-tabs",
                "gp-india-drawer",
                "view-IN_DEPTH",
                "view-IN_CHAIN",
                "view-IN_WATCH",
                "view-IN_ORDER",
                "india-order-form",
                "lightweight-charts@5",
            ):
                assert marker in idx_html, f"Missing UI marker in index.html: {marker}"

            app_js = client.get("/static/app.js").text
            for marker in (
                "IN_DEPTH",
                "IN_CHAIN",
                "IN_WATCH",
                "IN_ORDER",
                "renderDepthLadderHtml",
                "refreshPaletteMatches",
                "submitIndiaOrderPreview",
                "toggleRegion",
                "CandlestickSeries",
                "HistogramSeries",
                "LineSeries",
                "addSeries(",
            ):
                assert marker in app_js, f"Missing JS marker in app.js: {marker}"

            for forbidden in ("addCandlestickSeries", "addHistogramSeries", "addLineSeries", ":8000"):
                assert forbidden not in app_js

            css_txt = client.get("/static/terminal.css").text
            for marker in ("#0b0e14", ".depth-ladder", ".cmd-palette", ".gp-india-drawer", ".dryrun-badge"):
                assert marker in css_txt
    finally:
        cache.close()

    # Static security guard on terminal/server.py: never pass --confirm or invoke auth login / submit_order
    server_src = (TERMINAL_DIR / "server.py").read_text(encoding="utf-8")
    assert '"--confirm"' not in server_src
    assert "'--confirm'" not in server_src
    tree = ast.parse(server_src, filename="terminal/server.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {"submit_order", "cancel_order", "run", "Popen"}
            if isinstance(node.func, ast.Name):
                assert node.func.id not in {"system", "popen"}
        if isinstance(node, ast.List):
            str_elems = [
                elt.value.strip().lower()
                for elt in node.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            ]
            assert str_elems != ["auth", "login"]


def test_real_hybrid_service_and_kite_provider_wiring(tmp_path: Path, monkeypatch):
    """Verify default create_app() wires real KiteCLIClient + HybridIndiaMarketService + KiteMarketProvider."""
    from tools.kite_cli_client import KiteCLIClient

    monkeypatch.setattr(KiteCLIClient, "is_installed", lambda self: False)

    cfg = TerminalConfig(
        cache_db=tmp_path / "real_wiring.db",
        sim_mode=True,
        portfolio_file=tmp_path / "missing.json",
    )
    app = create_app(config=cfg)
    with TestClient(app) as client:
        r_st = client.get("/api/india/status")
        assert r_st.status_code == 200
        st = r_st.json()
        assert st["session_active"] is False
        assert st["mode"] == "yfinance 24/7 Fallback"

        r_srch = client.get("/api/india/search", params={"q": "RELIANCE", "exchange": "NSE"})
        assert r_srch.status_code == 200
        assert any(row["tradingsymbol"] == "RELIANCE" for row in r_srch.json()["results"])

        r_oc = client.get("/api/india/option-chain/NIFTY")
        assert r_oc.status_code == 200
        assert r_oc.json()["needs_login"] is True

        r_ord = client.post(
            "/api/india/order-preview",
            json={
                "exchange": "NSE",
                "tradingsymbol": "TCS",
                "transaction_type": "BUY",
                "order_type": "LIMIT",
                "quantity": 5,
                "product": "CNC",
                "price": 4000.0,
            },
        )
        assert r_ord.status_code == 200
        ord_data = r_ord.json()
        assert ord_data["dry_run"] is True
        assert ord_data["submitted"] is False
        assert ord_data["estimated_value_inr"] == 20000.0
        assert ord_data["charges"]["total"] > 0
