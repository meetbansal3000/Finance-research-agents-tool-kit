"""
tests/test_deep_researcher_client.py - Unit tests for DeepResearcherClient & sidecar telemetry
"""

from __future__ import annotations

import json
import sys
import os
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tools.deep_researcher_client import DeepResearcherClient, read_portfolio_sidecar_status
from tools.ledger import ProvenanceLedger


def test_health_offline_graceful():
    client = DeepResearcherClient(base_url="http://127.0.0.1:59999")
    with patch("tools.deep_researcher_client.httpx.get", side_effect=OSError("connection refused")):
        res = client.check_health()
    assert res["reachable"] is False
    assert res["status"] == "offline"
    assert "connection refused" in res["error"]


def test_health_online_and_mcp_connect():
    client = DeepResearcherClient(base_url="http://127.0.0.1:8000")
    mock_health = MagicMock(status_code=200, content=b'{"status":"healthy","dask_available":true,"db":"ok"}')
    mock_health.json.return_value = {"status": "healthy", "dask_available": True, "db": "ok"}

    mock_connect = MagicMock(status_code=200, content=b'{"source_id":"financial_datasets"}')
    mock_connect.json.return_value = {
        "source_id": "financial_datasets",
        "status": "auth_required",
        "auth_url": "https://mcp.financialdatasets.ai/authorize?state=abc",
        "expires_at": "2026-11-28T21:30:00Z",
    }

    with patch("tools.deep_researcher_client.httpx.get", return_value=mock_health):
        h = client.check_health()
    assert h["reachable"] is True
    assert h["dask_available"] is True

    with patch("tools.deep_researcher_client.httpx.post", return_value=mock_connect):
        c = client.connect_financial_datasets()
    assert c["status"] == "auth_required"
    assert c["auth_url"].startswith("https://mcp.financialdatasets.ai/authorize")


def test_submit_409_mcp_auth_required_and_chat_ledger():
    client = DeepResearcherClient(base_url="http://127.0.0.1:8000")
    mock_409 = MagicMock(status_code=409, content=b'{"error":"mcp_auth_required"}')
    mock_409.json.return_value = {
        "error": "mcp_auth_required",
        "message": "Connect source first.",
        "sources": [{"source_id": "financial_datasets", "status": "not_connected", "auth_url": "https://example/auth"}],
    }
    with patch("tools.deep_researcher_client.httpx.post", return_value=mock_409):
        sub = client.submit_async_job("NVDA query", enabled_sources=["web_search", "financial_datasets"])
    assert sub["ok"] is False
    assert sub["auth_required"] is True
    assert sub["sources"][0]["source_id"] == "financial_datasets"

    ledger = ProvenanceLedger(run_id="test_dr_ledger")
    mock_chat = MagicMock(status_code=200, content=b'{"choices":[]}')
    mock_chat.json.return_value = {
        "choices": [{"message": {"content": "NVDA Blackwell demand remains strong [Tavily]."}}],
        "workflow_outcome": {"status": "success"},
    }
    with patch("tools.deep_researcher_client.httpx.post", return_value=mock_chat):
        chat = client.run_chat("NVDA catalyst check", ledger=ledger, ticker="NVDA")
    assert chat["ok"] is True
    assert "Blackwell" in chat["content"]
    assert chat["ledger_id"] is not None
    entry = ledger.get_entry(chat["ledger_id"])
    assert entry["source_tag"] == "DEEP_RESEARCHER_AGENT"


def test_read_portfolio_sidecar_status(tmp_path):
    missing = read_portfolio_sidecar_status(str(tmp_path / "does_not_exist.jsonl"))
    assert missing["available"] is False

    log_file = tmp_path / "management_log.jsonl"
    log_file.write_text(
        json.dumps({
            "timestamp_et": "2026-11-28T16:05:30-05:00",
            "market_open": False,
            "total_equity": 1001298.0,
            "cash_balance": 65087.2,
            "total_invested": 934912.8,
            "open_positions": 15,
            "portfolio_return_pct": 0.13,
            "actions_taken": [],
        }) + "\n",
        encoding="utf-8",
    )
    res = read_portfolio_sidecar_status(str(log_file))
    assert res["available"] is True
    assert res["runs_logged"] == 1
    assert res["total_equity"] == 1001298.0
    assert res["open_positions"] == 15
