"""Security regression tests for Meridian Terminal API, WS, JS sinks, TradingView, and Dashboard."""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from terminal.cache import SQLiteTTLCache
from terminal.config import TerminalConfig
from terminal.desk_bridge import DeskBridge
from terminal.market_hub import MarketHub
from terminal.research_bridge import ResearchBridge
from terminal.server import _sanitize_error_msg, create_app
from tests.test_terminal_api_and_ws import (
    _StubAlpacaProvider,
    _StubEdgarProvider,
    _StubFinnhubProvider,
    _StubFredProvider,
)
from tests.test_terminal_india_routes import _StubIndiaMarketService, _StubKiteMarketProvider
from tools.tradingview import (
    _safe_json_for_script,
    get_tradingview_web_url,
    render_tradingview_advanced_chart,
    render_tradingview_company_profile,
    render_tradingview_financials,
    render_tradingview_technical_analysis,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_app(tmp_path: Path):
    cfg = TerminalConfig(
        cache_db=tmp_path / "sec_test.db",
        sim_mode=True,
        portfolio_file=tmp_path / "missing_portfolio.json",
    )
    cache = SQLiteTTLCache(cfg.cache_db)
    alpaca = _StubAlpacaProvider()
    hub = MarketHub(config=cfg, cache=cache, alpaca_provider=alpaca, sim_interval=0.05)
    desk = DeskBridge(portfolio_file=cfg.portfolio_file, watchlist_file=tmp_path / "missing_wl.json")
    research = ResearchBridge(db_path=cfg.cache_db)
    mock_kite_cli = MagicMock()
    mock_kite_cli.is_installed.return_value = True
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
        india_market_service=_StubIndiaMarketService(session_active=False),
        kite_provider=_StubKiteMarketProvider(),
        kite_client=mock_kite_cli,
    )
    return app, cache


def test_ws_origin_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MERIDIAN_TERMINAL_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("MERIDIAN_TERMINAL_API_TOKEN", raising=False)
    app, cache = _make_app(tmp_path)
    try:
        with TestClient(app) as client:
            # Cross-origin rejected with 1008 before accept
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with client.websocket_connect("/ws/market?sim=1", headers={"Origin": "https://evil.example"}):
                    pass
            assert exc_info.value.code == 1008

            # Loopback subdomain spoof rejected
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with client.websocket_connect(
                    "/ws/market?sim=1", headers={"Origin": "http://127.0.0.1.evil.example"}
                ):
                    pass
            assert exc_info.value.code == 1008

            # Loopback allowed
            with client.websocket_connect("/ws/market?sim=1", headers={"Origin": "http://127.0.0.1:8080"}) as ws:
                ws.send_json({"action": "ping"})
                assert ws.receive_json() == {"type": "pong"}

            # Missing Origin allowed (non-browser CLI/tests)
            with client.websocket_connect("/ws/market?sim=1") as ws:
                ws.send_json({"action": "ping"})
                assert ws.receive_json() == {"type": "pong"}

            # Explicitly allowlisted origin allowed
            monkeypatch.setenv("MERIDIAN_TERMINAL_ALLOWED_ORIGINS", "https://terminal.internal.example")
            with client.websocket_connect(
                "/ws/market?sim=1", headers={"Origin": "https://terminal.internal.example"}
            ) as ws:
                ws.send_json({"action": "ping"})
                assert ws.receive_json() == {"type": "pong"}
    finally:
        cache.close()


def test_optional_api_token_enforcement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MERIDIAN_TERMINAL_API_TOKEN", "s3cr3t-tok-123")
    app, cache = _make_app(tmp_path)
    try:
        with TestClient(app) as client:
            # POST /api/research/AAPL/run
            r_no = client.post("/api/research/AAPL/run", json={"offline": True})
            assert r_no.status_code == 401
            r_bad = client.post(
                "/api/research/AAPL/run",
                json={"offline": True},
                headers={"Authorization": "Bearer wrong"},
            )
            assert r_bad.status_code == 401
            r_bearer = client.post(
                "/api/research/AAPL/run",
                json={"offline": True},
                headers={"Authorization": "Bearer s3cr3t-tok-123"},
            )
            assert r_bearer.status_code == 200
            r_hdr = client.post(
                "/api/research/AAPL/run",
                json={"offline": True},
                headers={"X-Meridian-Token": "s3cr3t-tok-123"},
            )
            assert r_hdr.status_code == 200

            # POST /api/india/order-preview
            order_payload = {
                "exchange": "NSE",
                "tradingsymbol": "RELIANCE",
                "transaction_type": "BUY",
                "order_type": "LIMIT",
                "quantity": 1,
                "product": "CNC",
                "price": 2500.0,
            }
            assert client.post("/api/india/order-preview", json=order_payload).status_code == 401
            assert (
                client.post(
                    "/api/india/order-preview",
                    json=order_payload,
                    headers={"X-Meridian-Token": "s3cr3t-tok-123"},
                ).status_code
                == 200
            )

            # WS /ws/market
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with client.websocket_connect("/ws/market?sim=1"):
                    pass
            assert exc_info.value.code == 1008

            with pytest.raises(WebSocketDisconnect) as exc_info:
                with client.websocket_connect("/ws/market?sim=1&token=wrong"):
                    pass
            assert exc_info.value.code == 1008

            with client.websocket_connect("/ws/market?sim=1&token=s3cr3t-tok-123") as ws:
                ws.send_json({"action": "ping"})
                assert ws.receive_json() == {"type": "pong"}

            with client.websocket_connect(
                "/ws/market?sim=1", headers={"Authorization": "Bearer s3cr3t-tok-123"}
            ) as ws:
                ws.send_json({"action": "ping"})
                assert ws.receive_json() == {"type": "pong"}
    finally:
        cache.close()


def test_oversized_post_body_and_ws_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MERIDIAN_TERMINAL_API_TOKEN", raising=False)
    app, cache = _make_app(tmp_path)
    try:
        with TestClient(app) as client:
            huge_body = json.dumps({"offline": True, "pad": "A" * (17 * 1024)})
            r = client.post(
                "/api/research/AAPL/run",
                content=huge_body,
                headers={"Content-Type": "application/json"},
            )
            assert r.status_code == 413

            with client.websocket_connect("/ws/market?sim=1") as ws:
                # >8 KB message rejected
                ws.send_text("X" * (9 * 1024))
                err = ws.receive_json()
                assert err["type"] == "error"
                assert "8 KB" in err["detail"]

                # >50 symbols rejected
                ws.send_json({"action": "subscribe", "symbols": [f"SYM{i}" for i in range(51)]})
                err2 = ws.receive_json()
                assert err2["type"] == "error"
                assert "50" in err2["detail"]
    finally:
        cache.close()


@pytest.mark.parametrize(
    "raw_json",
    [
        '{"exchange":"NSE","tradingsymbol":"RELIANCE","transaction_type":"BUY","order_type":"LIMIT","quantity":1,"product":"CNC","price":NaN}',
        '{"exchange":"NSE","tradingsymbol":"RELIANCE","transaction_type":"BUY","order_type":"LIMIT","quantity":1,"product":"CNC","price":Infinity}',
        '{"exchange":"NSE","tradingsymbol":"RELIANCE","transaction_type":"BUY","order_type":"LIMIT","quantity":1,"product":"CNC","trigger_price":NaN}',
        '{"exchange":"NSE","tradingsymbol":"RELIANCE","transaction_type":"BUY","order_type":"LIMIT","quantity":1,"product":"CNC","trigger_price":Infinity}',
        '{"exchange":"NSE","tradingsymbol":"RELIANCE","transaction_type":"BUY","order_type":"LIMIT","quantity":1,"product":"CNC","price":-10}',
        '{"exchange":"INVALID","tradingsymbol":"RELIANCE","transaction_type":"BUY","order_type":"LIMIT","quantity":1,"product":"CNC","price":100}',
        '{"exchange":"NSE","tradingsymbol":"-CONFIRM","transaction_type":"BUY","order_type":"LIMIT","quantity":1,"product":"CNC","price":100}',
        '{"exchange":"NSE","tradingsymbol":"RELIANCE","transaction_type":"BUY","order_type":"LIMIT","quantity":1,"product":"CNC","price":100,"tag":"-badtag"}',
        '{"exchange":"NSE","tradingsymbol":"RELIANCE","transaction_type":"BUY","order_type":"LIMIT","quantity":1,"product":"INVALID","price":100}',
        '{"exchange":"NSE","tradingsymbol":"RELIANCE","transaction_type":"BUY","order_type":"LIMIT","quantity":1,"product":"CNC","price":100,"validity":"INVALID"}',
        '{"exchange":"NSE","tradingsymbol":"RELIANCE","transaction_type":"BUY","order_type":"LIMIT","quantity":1,"product":"CNC","price":100,"variety":"invalid"}',
    ],
)
def test_india_order_preview_rejects_invalid_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_json: str
):
    monkeypatch.delenv("MERIDIAN_TERMINAL_API_TOKEN", raising=False)
    app, cache = _make_app(tmp_path)
    try:
        with TestClient(app) as client:
            r = client.post(
                "/api/india/order-preview",
                content=raw_json,
                headers={"Content-Type": "application/json"},
            )
            assert r.status_code == 400, f"Expected 400 for {raw_json}, got {r.status_code}: {r.text}"
    finally:
        cache.close()


def test_sanitize_error_msg_scrubs_secrets_and_truncates():
    msg = (
        "HTTP 500 calling https://api.telegram.org/bot123456:ABCDEF_ghij/sendMessage"
        "?token=supersecret&api_key=k1&apikey=k2&key=k3 " + ("Z" * 300)
    )
    cleaned = _sanitize_error_msg(msg)
    assert "supersecret" not in cleaned
    assert "123456:ABCDEF_ghij" not in cleaned
    assert "=k1" not in cleaned
    assert "=k2" not in cleaned
    assert "=k3" not in cleaned
    assert "/bot[REDACTED]/" in cleaned
    assert "[REDACTED]" in cleaned
    assert len(cleaned) <= 240


def test_tradingview_xss_neutralization_and_url_encoding():
    payloads = [
        '"><script>alert(1)</script>',
        "</script><script>alert(1)</script>",
    ]
    renderers = [
        render_tradingview_advanced_chart,
        render_tradingview_technical_analysis,
        render_tradingview_financials,
        render_tradingview_company_profile,
    ]
    for payload in payloads:
        url = get_tradingview_web_url(payload)
        assert "<script" not in url.lower()
        assert '"' not in url
        assert url == "https://www.tradingview.com/chart/?symbol=NASDAQ:AAPL"

        for fn in renderers:
            kwargs = {"height": '400"><script>alert(1)</script>'}
            if fn in (render_tradingview_advanced_chart, render_tradingview_technical_analysis):
                kwargs["interval"] = 'D"><script>alert(1)</script>'
            rendered = fn(payload, **kwargs)
            assert "alert(1)" not in rendered
            assert "</script><script>" not in rendered.lower()
            assert "NASDAQ:AAPL" in rendered

    # Script-context JSON escaper escapes closing tag sequence
    assert "</" not in _safe_json_for_script({"x": "</script>"})
    assert "<\\/" in _safe_json_for_script({"x": "</script>"})


def test_app_js_safe_url_and_escaped_sinks():
    app_js = (REPO_ROOT / "terminal" / "static" / "app.js").read_text(encoding="utf-8")
    assert "function safeUrl(" in app_js
    assert 'parsed.protocol === "http:" || parsed.protocol === "https:"' in app_js

    # Every href= template literal in app.js must go through safeUrl + escapeHtml
    hrefs = re.findall(r'href="([^"]+)"', app_js)
    assert len(hrefs) >= 2
    assert "safeFilingUrl" in app_js
    assert "safeItemUrl" in app_js
    for href_val in hrefs:
        assert "escapeHtml(" in href_val
        assert "safe" in href_val.lower()

    # Recommendations table cells coerced to numbers & escaped
    assert "escapeHtml(Number(r.strong_buy ?? r.strongBuy ?? 0) || 0)" in app_js
    assert "escapeHtml(Number(r.strong_sell ?? r.strongSell ?? 0) || 0)" in app_js
    assert "escapeHtml(b.orders ??" in app_js
    assert "escapeHtml(s.orders ??" in app_js
    assert 'data-oc-ltp="${escapeHtml(ceLtp ?? "")}"' in app_js
    assert 'data-oc-ltp="${escapeHtml(peLtp ?? "")}"' in app_js


def test_dashboard_escapes_tradingview_web_url():
    dash_src = (REPO_ROOT / "dashboard.py").read_text(encoding="utf-8")
    assert 'if tv_web_url.startswith(("https://", "http://")):' in dash_src
    assert "safe_tv_url = html.escape(tv_web_url, quote=True)" in dash_src
    assert "<meta http-equiv='refresh' content='0; url={safe_tv_url}'>" in dash_src
    assert '<a href="{safe_tv_url}" target="_blank" rel="noopener noreferrer">' in dash_src
