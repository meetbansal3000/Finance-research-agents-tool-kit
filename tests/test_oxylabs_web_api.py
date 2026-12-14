"""Mocked-transport unit tests for tools/oxylabs_web_api.py."""

from __future__ import annotations

import json

import httpx
import pytest

from tools.oxylabs_web_api import (
    AuthenticationError,
    OxylabsWebApiClient,
    WebApiError,
    infer_country_from_url,
)

DUMMY_KEY = "test-dummy-oxylabs-key-never-real"


def _make_client(handler, monkeypatch, max_attempts: int = 3) -> tuple[OxylabsWebApiClient, list[float]]:
    monkeypatch.setenv("OXYLABS_WEB_API_KEY", DUMMY_KEY)
    sleeps: list[float] = []
    client = OxylabsWebApiClient(
        max_attempts=max_attempts,
        transport=httpx.MockTransport(handler),
        sleep_fn=sleeps.append,
    )
    return client, sleeps


def test_search_sends_bearer_auth_and_accepts_any_2xx(monkeypatch):
    seen_auth: list[str] = []
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization", ""))
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            201,
            json={
                "state": "done",
                "results": [{"title": "Hit 1", "url": "https://example.com/a", "outline": ["..."]}],
                "metadata": {"request_id": "req-2xx-001"},
            },
        )

    client, _ = _make_client(handler, monkeypatch)
    res = client.search("nvidia earnings", max_results=50, location="us")
    assert seen_auth == [f"Bearer {DUMMY_KEY}"]
    assert seen_payloads[0]["max_results"] == 20  # capped <= 20
    assert seen_payloads[0]["location"] == "US"
    assert res["metadata"]["request_id"] == "req-2xx-001"


def test_search_companies_omits_location(monkeypatch):
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/search/companies"
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"results": [], "metadata": {"request_id": "req-comp-1"}})

    client, _ = _make_client(handler, monkeypatch)
    client.search_companies("semiconductors", max_results=5)
    assert "location" not in seen_payloads[0]


def test_401_raises_authentication_error_without_retry(monkeypatch):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, json={"title": "UNAUTHORIZED", "detail": "Invalid token", "metadata": {"request_id": "req-401"}})

    client, sleeps = _make_client(handler, monkeypatch)
    with pytest.raises(AuthenticationError) as exc_info:
        client.search("test query")
    assert calls == 1
    assert sleeps == []
    assert exc_info.value.request_id == "req-401"


def test_400_surfaces_field_pointer_without_retry(monkeypatch):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            400,
            json={
                "status": 400,
                "title": "VALIDATION_ERROR",
                "detail": "1 request field is invalid",
                "metadata": {"request_id": "req-400"},
                "errors": [{"pointer": "#/max_results", "detail": "Input should be <= 20"}],
            },
        )

    client, sleeps = _make_client(handler, monkeypatch)
    with pytest.raises(WebApiError) as exc_info:
        client.search("test query")
    assert calls == 1
    assert sleeps == []
    assert "#/max_results" in str(exc_info.value)


def test_retries_on_429_5xx_and_timeout_then_succeeds(monkeypatch):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        if calls == 2:
            return httpx.Response(503, json={"title": "UPSTREAM_BUSY", "detail": "retry", "metadata": {"request_id": "req-503"}})
        return httpx.Response(200, json={"results": [{"url": "https://example.com"}], "metadata": {"request_id": "req-ok-3"}})

    client, sleeps = _make_client(handler, monkeypatch, max_attempts=3)
    res = client.search("retry test")
    assert calls == 3
    assert len(sleeps) == 2
    assert res["metadata"]["request_id"] == "req-ok-3"


def test_429_exhausts_max_attempts(monkeypatch):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, json={"title": "QUOTA_EXCEEDED", "detail": "Quota hit", "metadata": {"request_id": f"req-429-{calls}"}})

    client, sleeps = _make_client(handler, monkeypatch, max_attempts=3)
    with pytest.raises(WebApiError) as exc_info:
        client.search("quota test")
    assert calls == 3
    assert len(sleeps) == 2
    assert exc_info.value.status_code == 429
    assert exc_info.value.request_id == "req-429-3"


def test_scrape_skeletal_retries_js_then_country_tld(monkeypatch):
    sent_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent_payloads.append(body)
        if len(sent_payloads) == 1:
            # Attempt 1: skeletal shell without run_js
            return httpx.Response(200, json={"results": [{"markdown": "Please enable JavaScript"}], "metadata": {"request_id": "r1"}})
        if len(sent_payloads) == 2:
            # Attempt 2: still empty with run_js=True
            return httpx.Response(200, json={"results": [{"markdown": ""}], "metadata": {"request_id": "r2"}})
        # Attempt 3: run_js=True + location="GB" succeeds
        return httpx.Response(
            200,
            json={
                "results": [{"url": "https://example.co.uk/report", "markdown": "Full UK financial report content " * 5}],
                "metadata": {"request_id": "r3"},
            },
        )

    client, _ = _make_client(handler, monkeypatch)
    page = client.scrape("https://example.co.uk/report")
    assert len(sent_payloads) == 3
    assert "run_js" not in sent_payloads[0]
    assert sent_payloads[1].get("run_js") is True and "location" not in sent_payloads[1]
    assert sent_payloads[2].get("run_js") is True and sent_payloads[2].get("location") == "GB"
    assert page["request_id"] == "r3"


def test_scrape_brand_cctld_skips_country_retry_and_reports_unreadable(monkeypatch):
    sent_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"results": [{"markdown": ""}], "metadata": {"request_id": "r-io"}})

    assert infer_country_from_url("https://coolstartup.io/docs") is None
    assert infer_country_from_url("https://news.lt/item") == "LT"
    assert infer_country_from_url("https://shop.es/item") == "ES"

    client, _ = _make_client(handler, monkeypatch)
    with pytest.raises(WebApiError, match="Page unreadable"):
        client.scrape("https://coolstartup.io/docs")
    assert len(sent_payloads) == 2  # initial + run_js=True, no country-TLD 3rd attempt for .io
