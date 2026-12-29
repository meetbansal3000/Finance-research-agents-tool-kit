"""Unit tests for the Meridian V3 Live Terminal tab integration in Streamlit."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from views.live_terminal_tab import (
    DEFAULT_CANDIDATE_URLS,
    is_local_terminal_url,
    resolve_terminal_url,
    sanitize_terminal_url,
)


def test_sanitize_terminal_url_accepts_http_and_rejects_unsafe_schemes():
    assert sanitize_terminal_url("http://127.0.0.1:8080/") == "http://127.0.0.1:8080"
    assert sanitize_terminal_url("https://terminal.example.com/app/") == "https://terminal.example.com/app"
    assert sanitize_terminal_url("javascript:alert(1)") == DEFAULT_CANDIDATE_URLS[0]
    assert sanitize_terminal_url("file:///etc/passwd") == DEFAULT_CANDIDATE_URLS[0]
    assert sanitize_terminal_url("") == DEFAULT_CANDIDATE_URLS[0]


def test_is_local_terminal_url_only_allows_loopback_http():
    assert is_local_terminal_url("http://127.0.0.1:8080") is True
    assert is_local_terminal_url("http://localhost:8085") is True
    assert is_local_terminal_url("https://127.0.0.1:8080") is False
    assert is_local_terminal_url("http://example.com:8080") is False


def test_resolve_terminal_url_picks_first_online_candidate():
    def _fake_probe(url: str, timeout: float = 0.6):
        if url.endswith(":8085"):
            return {"online": True, "url": url, "status_code": 200, "payload": {"status": "ok"}, "error": ""}
        return {"online": False, "url": url, "status_code": None, "payload": {}, "error": "refused"}

    with patch("views.live_terminal_tab.probe_terminal_health", side_effect=_fake_probe):
        url, health = resolve_terminal_url(env_url="")
    assert url == "http://127.0.0.1:8085"
    assert health["online"] is True


def test_dashboard_wires_live_terminal_v3_tab():
    root = Path(__file__).resolve().parent.parent
    dash_src = (root / "dashboard.py").read_text(encoding="utf-8")
    assert '"Live Terminal (V3)"' in dash_src
    assert "from views.live_terminal_tab import render_live_terminal_tab" in dash_src
