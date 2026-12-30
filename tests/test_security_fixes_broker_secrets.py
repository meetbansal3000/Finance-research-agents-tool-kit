"""Security regression tests for broker guards, secret redaction, XXE, and alert hardening."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import logging
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from terminal.cache import SQLiteTTLCache
from terminal.config import TerminalConfig
from terminal.providers import multi_news
from terminal.providers.finnhub_feed import FinnhubProvider
from terminal.providers.fred_provider import FredProvider
from tools.alert_dispatcher import WebhookAlertDispatcher
from tools.broker_client import AlpacaBrokerClient, validate_trading_mode_guard
from tools.telegram_bot import TelegramCommandBot


# =============================================================================
# 1. TRADING MODE GUARD & URL ENCODING TESTS
# =============================================================================


@pytest.mark.parametrize(
    "bypass_url",
    [
        "https://api.alpaca.markets/?x=paper-api.alpaca.markets",
        "https://api.alpaca.markets/#paper",
        "https://api.alpaca.markets/paper",
        "https://live-trading.brokerage.com/v1",
        "https://broker.live.example.com/v1",
        "live://kite.zerodha.com",
    ],
)
def test_validate_trading_mode_guard_rejects_live_and_bypass_urls(monkeypatch, bypass_url):
    monkeypatch.delenv("TRADING_MODE", raising=False)
    monkeypatch.delenv("LIVE_TRADING_ENABLED", raising=False)

    with pytest.raises(ValueError, match="Live trading URL"):
        validate_trading_mode_guard(is_paper=True, base_url=bypass_url, allow_live=False)

    with pytest.raises(ValueError, match="Live trading is strictly prohibited"):
        validate_trading_mode_guard(is_paper=False, base_url=bypass_url, allow_live=True)


def test_validate_trading_mode_guard_rejects_plaintext_http_alpaca():
    with pytest.raises(ValueError, match="Plaintext HTTP"):
        validate_trading_mode_guard(is_paper=True, base_url="http://paper-api.alpaca.markets")
    with pytest.raises(ValueError, match="Plaintext HTTP"):
        validate_trading_mode_guard(is_paper=True, base_url="http://api.alpaca.markets")


def test_validate_trading_mode_guard_allows_paper_and_triple_locked_live_scheme(monkeypatch):
    monkeypatch.delenv("TRADING_MODE", raising=False)
    monkeypatch.delenv("LIVE_TRADING_ENABLED", raising=False)

    # Valid paper URL passes
    validate_trading_mode_guard(is_paper=True, base_url="https://paper-api.alpaca.markets")

    # live://kite.zerodha.com blocked unless all 3 flags are set and is_paper=False
    with pytest.raises(ValueError):
        validate_trading_mode_guard(is_paper=False, base_url="live://kite.zerodha.com", allow_live=True)

    monkeypatch.setenv("TRADING_MODE", "live")
    with pytest.raises(ValueError):
        validate_trading_mode_guard(is_paper=False, base_url="live://kite.zerodha.com", allow_live=True)

    monkeypatch.setenv("LIVE_TRADING_ENABLED", "true")
    with pytest.raises(ValueError):
        validate_trading_mode_guard(is_paper=False, base_url="live://kite.zerodha.com", allow_live=False)

    with pytest.raises(ValueError):
        validate_trading_mode_guard(is_paper=True, base_url="live://kite.zerodha.com", allow_live=True)

    # Triple-locked live scheme passes
    validate_trading_mode_guard(is_paper=False, base_url="live://kite.zerodha.com", allow_live=True)


def test_alpaca_cancel_close_and_get_orders_url_encode_inputs(monkeypatch):
    seen_urls: list[tuple[str, str]] = []

    client = AlpacaBrokerClient(is_paper=True, api_key="PKTEST123456", secret_key="SKTEST123456")

    def fake_request_text(method, url, *, json_body=None, timeout=12.0):
        seen_urls.append((method, url))
        return json.dumps({"id": "ord-1", "status": "closed"}) if method == "DELETE" else json.dumps([])

    monkeypatch.setattr(client, "_request_text", fake_request_text)

    ok_cancel, _ = client.cancel_order("../foo?bar=1#baz")
    assert ok_cancel is True
    assert seen_urls[-1] == (
        "DELETE",
        "https://paper-api.alpaca.markets/v2/orders/..%2Ffoo%3Fbar%3D1%23baz",
    )

    ok_close, _, _ = client.close_position("../aapl?x=1")
    assert ok_close is True
    assert seen_urls[-1] == (
        "DELETE",
        "https://paper-api.alpaca.markets/v2/positions/..%2FAAPL%3FX%3D1?cancel_orders=true",
    )

    client.get_orders(status="open&limit=9999", limit=10)
    assert seen_urls[-1] == (
        "GET",
        "https://paper-api.alpaca.markets/v2/orders?status=open%26limit%3D9999&limit=10",
    )


# =============================================================================
# 2. FINNHUB & FRED API KEY REDACTION TESTS
# =============================================================================


def _make_cfg(tmp_path: Path, **overrides) -> TerminalConfig:
    defaults = dict(
        cache_db=tmp_path / "sec_cache.db",
        alpaca_api_key="",
        alpaca_secret_key="",
        finnhub_api_key="",
        fred_api_key="",
        finnhub_rpm=6000,
        finnhub_burst=50,
        fred_rpm=6000,
        fred_burst=50,
    )
    defaults.update(overrides)
    return TerminalConfig(**defaults)


def test_finnhub_redacts_token_from_warnings(tmp_path):
    secret = "SUPER_SECRET_FINNHUB_TOKEN_98765"

    def handler(request: httpx.Request) -> httpx.Response:
        if "company-news" in request.url.path:
            return httpx.Response(500, text="server error", request=request)
        if "insider-transactions" in request.url.path:
            raise httpx.ConnectError(f"boom for {request.url}", request=request)
        if "earnings" in request.url.path:
            return httpx.Response(429, text="rate limit", request=request)
        raise httpx.ReadTimeout(f"timeout {secret}", request=request)

    async def _run():
        cfg = _make_cfg(tmp_path, finnhub_api_key=secret)
        cache = SQLiteTTLCache(cfg.cache_db)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            prov = FinnhubProvider(config=cfg, cache=cache, client=client)
            bundle = await prov.get_company_bundle("AAPL", news_limit=5)
        cache.close()
        return bundle

    bundle = asyncio.run(_run())
    assert len(bundle["warnings"]) == 4
    joined = "\n".join(bundle["warnings"])
    assert secret not in joined
    assert "token=***" in joined or "***" in joined


def test_fred_redacts_api_key_from_warnings(tmp_path):
    secret = "SUPER_SECRET_FRED_KEY_12345"
    empty_parquet = tmp_path / "missing_macro.parquet"

    def handler(request: httpx.Request) -> httpx.Response:
        sid = request.url.params.get("series_id", "")
        if sid == "FEDFUNDS":
            raise httpx.ConnectError(f"connection failed for {request.url}", request=request)
        return httpx.Response(503, text="unavailable", request=request)

    async def _run():
        cfg = _make_cfg(tmp_path, fred_api_key=secret)
        cache = SQLiteTTLCache(cfg.cache_db)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            prov = FredProvider(
                config=cfg,
                cache=cache,
                parquet_path=empty_parquet,
                client=client,
            )
            snap = await prov.get_macro_snapshot(days=5)
        cache.close()
        return snap

    snap = asyncio.run(_run())
    joined = "\n".join(snap.warnings)
    assert secret not in joined
    assert "api_key=***" in joined


# =============================================================================
# 3. MULTI_NEWS XXE / BILLION LAUGHS & SHA-256 TESTS
# =============================================================================


def test_multi_news_rejects_billion_laughs_xml(monkeypatch):
    billion_laughs = """<?xml version="1.0"?>
    <!DOCTYPE lolz [
      <!ENTITY lol "lol">
      <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
      <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
    ]>
    <rss version="2.0"><channel>
      <item><title>&lol3;</title><link>https://example.com</link></item>
    </channel></rss>"""

    # Default path (defusedxml installed)
    assert multi_news._parse_rss_items(billion_laughs, "AAPL", "Google News", 5) == []

    # Fallback guard path (simulate defusedxml unavailable)
    monkeypatch.setattr(multi_news, "_HAS_DEFUSEDXML", False)
    assert multi_news._parse_rss_items(billion_laughs, "AAPL", "Google News", 5) == []


def test_multi_news_uses_sha256_item_id():
    xml = """<?xml version="1.0"?>
    <rss version="2.0"><channel>
      <item>
        <title>Test Headline</title>
        <guid>guid-123</guid>
        <link>https://example.com/1</link>
      </item>
    </channel></rss>"""
    items = multi_news._parse_rss_items(xml, "AAPL", "Yahoo Finance", 5)
    assert len(items) == 1
    expected_hash = hashlib.sha256(b"Yahoo Finance:guid-123").hexdigest()[:16]
    assert items[0].id == f"yahoo-finance-{expected_hash}"


# =============================================================================
# 4. ALERT DISPATCHER SECRET, SSRF & TOKEN REDACTION TESTS
# =============================================================================


def test_alert_dispatcher_skips_generic_webhook_without_secret(monkeypatch):
    monkeypatch.delenv("GENERIC_WEBHOOK_SECRET", raising=False)
    called = []
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: called.append((a, kw)))

    disp = WebhookAlertDispatcher(generic_url="https://hooks.example.com/alerts")
    res = disp._broadcast({"event_type": "TEST", "severity": "INFO", "symbol": "AAPL", "message": "hi"})
    assert res["generic_rest"]["status"] == "SKIPPED_NO_SECRET"
    assert called == []


def test_alert_dispatcher_signs_generic_webhook_with_env_secret(monkeypatch):
    monkeypatch.setenv("GENERIC_WEBHOOK_SECRET", "prod-webhook-key-xyz")
    captured = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def getcode(self):
            return 200

    def fake_urlopen(req, timeout=10):
        captured["body"] = req.data
        captured["sig"] = req.get_header("X-signature-sha256")
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    disp = WebhookAlertDispatcher(generic_url="https://hooks.example.com/alerts")
    res = disp._broadcast({"event_type": "TEST", "severity": "INFO", "symbol": "AAPL", "message": "hi"})
    assert res["generic_rest"] == {"status": "DELIVERED", "status_code": 200}
    expected_sig = hmac.new(b"prod-webhook-key-xyz", captured["body"], hashlib.sha256).hexdigest()
    assert captured["sig"] == expected_sig


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://hooks.example.com/alert",
        "http://hooks.example.com/alert",
        "http://169.254.169.254/latest/meta-data/",
        "https://169.254.169.254/latest/meta-data/",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://127.0.0.1/hook",
        "https://10.0.0.1/hook",
        "https://localhost/hook",
    ],
)
def test_alert_dispatcher_rejects_unsafe_webhook_urls(monkeypatch, bad_url):
    called = []
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: called.append(a))

    disp = WebhookAlertDispatcher()
    res = disp._send_http_json(bad_url, {"hello": "world"})
    assert res["status"] == "INVALID_URL"
    assert called == []


def test_alert_dispatcher_scrubs_telegram_token_from_errors(monkeypatch):
    token = "99887766:ABC_SUPER_SECRET_BOT_TOKEN"

    def fake_http_error(req, timeout=10):
        raise urllib.error.HTTPError(
            url=f"https://api.telegram.org/bot{token}/sendMessage",
            code=403,
            msg=f"Forbidden on https://api.telegram.org/bot{token}/sendMessage",
            hdrs=None,
            fp=io.BytesIO(b"forbidden"),
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_http_error)
    disp = WebhookAlertDispatcher(telegram_token=token, telegram_chat_id="12345")
    res = disp._send_http_json(f"https://api.telegram.org/bot{token}/sendMessage", {"text": "x"})
    assert res["status"] == "HTTP_ERROR"
    assert token not in res["error"]
    assert "/bot***/" in res["error"]

    def fake_conn_error(req, timeout=10):
        raise OSError(f"failed dialing https://api.telegram.org/bot{token}/sendMessage")

    monkeypatch.setattr("urllib.request.urlopen", fake_conn_error)
    res2 = disp._send_http_json(f"https://api.telegram.org/bot{token}/sendMessage", {"text": "x"})
    assert res2["status"] == "CONNECTION_ERROR"
    assert token not in res2["error"]
    assert "/bot***/" in res2["error"]


# =============================================================================
# 5. TELEGRAM BOT TOKEN SCRUBBING TESTS
# =============================================================================


def test_telegram_bot_scrubs_token_from_poll_logs(tmp_path, monkeypatch, caplog):
    token = "55443322:XYZ_TELEGRAM_BOT_SECRET"
    engine = MagicMock()
    engine.load_portfolio.return_value = {"positions": []}
    mgr = MagicMock()
    mgr.state_path = str(tmp_path / "state.json")
    disp = MagicMock(spec=WebhookAlertDispatcher)
    bot = TelegramCommandBot(
        token=token,
        chat_id="8882646622",
        engine=engine,
        mgr=mgr,
        status_path=str(tmp_path / "status.json"),
        dispatcher=disp,
        poll_timeout=0,
    )

    def fail_poll_http():
        raise urllib.error.HTTPError(
            url=f"https://api.telegram.org/bot{token}/getUpdates",
            code=500,
            msg=f"Server Error https://api.telegram.org/bot{token}/getUpdates",
            hdrs=None,
            fp=io.BytesIO(b"err"),
        )

    monkeypatch.setattr(bot, "poll_once", fail_poll_http)
    monkeypatch.setattr(bot._stop_event, "wait", lambda _s: (bot._stop_event.set() or True))

    with caplog.at_level(logging.WARNING, logger="tools.telegram_bot"):
        bot._poll_loop()

    assert token not in caplog.text
    assert "/bot***/" in caplog.text

    # Also verify non-HTTP exceptions in _poll_loop are scrubbed
    caplog.clear()
    bot._stop_event.clear()

    def fail_poll_generic():
        raise RuntimeError(f"network drop on /bot{token}/getUpdates")

    monkeypatch.setattr(bot, "poll_once", fail_poll_generic)
    with caplog.at_level(logging.WARNING, logger="tools.telegram_bot"):
        bot._poll_loop()

    assert token not in caplog.text
    assert "/bot***/" in caplog.text

    # Verify poll_once command error log also does not leak the token
    caplog.clear()
    monkeypatch.setattr(bot, "poll_once", TelegramCommandBot.poll_once.__get__(bot, TelegramCommandBot))

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(
                {
                    "ok": True,
                    "result": [
                        {
                            "update_id": 1,
                            "message": {"chat": {"id": 8882646622}, "text": "/status"},
                        }
                    ],
                }
            ).encode("utf-8")

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=0: _FakeResp())
    monkeypatch.setattr(
        bot,
        "handle_command",
        lambda _cid, _txt: (_ for _ in ()).throw(
            RuntimeError(f"boom https://api.telegram.org/bot{token}/sendMessage")
        ),
    )
    monkeypatch.setattr(bot, "send_message", lambda *_a, **_kw: [])

    with caplog.at_level(logging.ERROR, logger="tools.telegram_bot"):
        bot.poll_once()

    assert token not in caplog.text
    assert "/bot***/" in caplog.text
