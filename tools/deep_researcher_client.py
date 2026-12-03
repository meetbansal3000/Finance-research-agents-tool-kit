"""
tools/deep_researcher_client.py - Client for Local NVIDIA Deep Researcher Agent & Financial Datasets MCP

Bridges the Streamlit Research Workstation (`dashboard.py`) with:
  1. Local NVIDIA Deep Researcher Agent Blueprint (`http://127.0.0.1:8000` by default)
     for live Tavily web search and async deep research workflows.
  2. Per-user Financial Datasets MCP OAuth2 status/connect flow (`/v1/auth/mcp/financial_datasets/*`).
  3. Local US-Market Portfolio Manager sidecar sync telemetry (`management_log.jsonl`), when present.

Gracefully degrades when the local Deep Researcher service or Windows sidecar log is unavailable
(e.g., on Streamlit Community Cloud), never crashing the UI or blocking core workflows.
"""

from __future__ import annotations

import json
import os
import pathlib
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from tools.ledger import ProvenanceLedger

try:
    from dotenv import load_dotenv
    load_dotenv(override=False)
except Exception:
    pass


DEFAULT_DEEP_RESEARCHER_URL = "http://127.0.0.1:8000"
DEFAULT_SIDECAR_LOG_PATH = r"C:\Users\HP\.gemini\config\sidecars\us-market-portfolio-manager\management_log.jsonl"
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _normalize_server_url(raw_url: Optional[str]) -> str:
    candidate = (raw_url or os.environ.get("DEEP_RESEARCHER_SERVER_URL") or "").strip()
    if not candidate:
        try:
            import streamlit as st
            if "DEEP_RESEARCHER_SERVER_URL" in st.secrets:
                candidate = str(st.secrets["DEEP_RESEARCHER_SERVER_URL"] or "").strip()
        except Exception:
            pass
    url = (candidate or DEFAULT_DEEP_RESEARCHER_URL).rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return DEFAULT_DEEP_RESEARCHER_URL
    if parsed.scheme == "http" and (parsed.hostname or "") not in _LOCAL_HOSTS:
        return DEFAULT_DEEP_RESEARCHER_URL
    return url


class DeepResearcherClient:
    """HTTP client for NVIDIA Deep Researcher Agent + Financial Datasets MCP OAuth2."""

    def __init__(self, base_url: Optional[str] = None, timeout: float = 90.0):
        self.base_url = _normalize_server_url(base_url)
        self.timeout = timeout

    def check_health(self) -> Dict[str, Any]:
        """Probe `/health` with a short timeout so offline UI checks never lag."""
        try:
            resp = httpx.get(f"{self.base_url}/health", timeout=2.5)
            if resp.status_code == 200:
                data = resp.json() if resp.content else {}
                return {
                    "reachable": True,
                    "base_url": self.base_url,
                    "status": data.get("status", "healthy"),
                    "dask_available": bool(data.get("dask_available", False)),
                    "db": data.get("db", "unknown"),
                }
            return {
                "reachable": False,
                "base_url": self.base_url,
                "status": f"http_{resp.status_code}",
                "error": f"HTTP {resp.status_code}",
            }
        except Exception as exc:
            return {
                "reachable": False,
                "base_url": self.base_url,
                "status": "offline",
                "error": str(exc)[:180],
            }

    def get_data_sources(self) -> List[Dict[str, Any]]:
        """List configured data sources and per-user auth status from Deep Researcher."""
        try:
            resp = httpx.get(f"{self.base_url}/v1/data_sources", timeout=4.0)
            if resp.status_code == 200:
                payload = resp.json()
                return payload if isinstance(payload, list) else []
        except Exception:
            pass
        return []

    def get_financial_datasets_status(self) -> Dict[str, Any]:
        """Inspect per-user OAuth2 status for the `financial_datasets` MCP source."""
        try:
            resp = httpx.get(f"{self.base_url}/v1/auth/mcp/financial_datasets/status", timeout=4.0)
            if resp.status_code == 200 and resp.content:
                data = resp.json()
                if isinstance(data, dict):
                    return data
            return {"source_id": "financial_datasets", "status": f"http_{resp.status_code}"}
        except Exception as exc:
            return {"source_id": "financial_datasets", "status": "offline", "error": str(exc)[:150]}

    def connect_financial_datasets(self) -> Dict[str, Any]:
        """Start MCP OAuth2 PKCE challenge and return authorization URL + expiry."""
        try:
            resp = httpx.post(
                f"{self.base_url}/v1/auth/mcp/financial_datasets/connect",
                timeout=8.0,
            )
            if resp.status_code == 200 and resp.content:
                data = resp.json()
                if isinstance(data, dict):
                    return data
            return {"source_id": "financial_datasets", "status": "error", "error": f"HTTP {resp.status_code}"}
        except Exception as exc:
            return {"source_id": "financial_datasets", "status": "offline", "error": str(exc)[:150]}

    def run_chat(
        self,
        query: str,
        ledger: Optional[ProvenanceLedger] = None,
        ticker: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run routed `/chat` query (Tavily web search / Deep Researcher escalation)."""
        try:
            resp = httpx.post(
                f"{self.base_url}/chat",
                headers={"Content-Type": "application/json", "X-DeepResearcher-Mode": "headless"},
                json={"messages": [{"role": "user", "content": query}]},
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                return {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:250]}"}
            data = resp.json() if resp.content else {}
            content = ""
            choices = data.get("choices") or []
            if choices and isinstance(choices[0], dict):
                content = str((choices[0].get("message") or {}).get("content") or "").strip()

            job_id: Optional[str] = None
            if data.get("type") == "job_escalation" and data.get("kind") == "deep_research":
                job_id = data.get("job_id")
            elif content.startswith("{"):
                try:
                    embedded = json.loads(content)
                    if isinstance(embedded, dict) and embedded.get("type") == "job_escalation":
                        job_id = embedded.get("job_id")
                except Exception:
                    pass

            ledger_id = None
            if ledger is not None and content and not job_id:
                ledger_id = ledger.record(
                    tool="deep_researcher.chat",
                    ticker=ticker,
                    inputs={"query": query[:140], "server_url": self.base_url},
                    output=content[:250] + ("..." if len(content) > 250 else ""),
                    raw_value=content,
                    source=f"NVIDIA Deep Researcher ({self.base_url})",
                    source_tag="DEEP_RESEARCHER_AGENT",
                )

            return {
                "ok": True,
                "content": content,
                "job_id": job_id,
                "status": (data.get("workflow_outcome") or {}).get("status", "success"),
                "ledger_id": ledger_id,
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:200]}

    def submit_async_job(
        self,
        query: str,
        agent_type: str = "shallow_researcher",
        enabled_sources: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Submit async Deep Researcher job; detects `409 mcp_auth_required` cleanly."""
        body: Dict[str, Any] = {"agent_type": agent_type, "input": query}
        if enabled_sources is not None:
            body["enabled_sources"] = list(enabled_sources)
        try:
            resp = httpx.post(
                f"{self.base_url}/v1/jobs/async/submit",
                headers={"Content-Type": "application/json", "X-DeepResearcher-Mode": "headless"},
                json=body,
                timeout=30.0,
            )
            if resp.status_code == 409:
                payload = resp.json() if resp.content else {}
                return {
                    "ok": False,
                    "auth_required": payload.get("error") == "mcp_auth_required",
                    "message": payload.get("message", "Data source authorization required"),
                    "sources": payload.get("sources") or [],
                }
            if resp.status_code != 200:
                return {"ok": False, "auth_required": False, "error": f"HTTP {resp.status_code}: {resp.text[:250]}"}
            data = resp.json() if resp.content else {}
            return {
                "ok": True,
                "auth_required": False,
                "job_id": data.get("job_id"),
                "status": data.get("status", "submitted"),
            }
        except Exception as exc:
            return {"ok": False, "auth_required": False, "error": str(exc)[:200]}

    def poll_job(self, job_id: str, timeout_s: float = 180.0, poll_interval_s: float = 3.0) -> Dict[str, Any]:
        """Poll an async Deep Researcher job until terminal state and fetch its report."""
        deadline = time.time() + timeout_s
        last_status: Dict[str, Any] = {}
        while time.time() < deadline:
            try:
                st_resp = httpx.get(f"{self.base_url}/v1/jobs/async/job/{job_id}", timeout=10.0)
                if st_resp.status_code == 200 and st_resp.content:
                    last_status = st_resp.json()
                    state = str(last_status.get("status") or "").lower()
                    if state in ("completed", "success"):
                        rep_resp = httpx.get(f"{self.base_url}/v1/jobs/async/job/{job_id}/report", timeout=15.0)
                        rep_data = rep_resp.json() if rep_resp.status_code == 200 and rep_resp.content else {}
                        return {"ok": True, "status": state, "report": rep_data.get("report", ""), "job_id": job_id}
                    if state in ("failed", "failure", "cancelled", "interrupted"):
                        return {"ok": False, "status": state, "error": last_status.get("error") or f"Job {state}"}
            except Exception as exc:
                last_status = {"error": str(exc)[:150]}
            time.sleep(poll_interval_s)
        return {"ok": False, "status": "timeout", "error": last_status.get("error") or "Timed out waiting for job"}


def read_portfolio_sidecar_status(log_path: Optional[str] = None) -> Dict[str, Any]:
    """Read latest US Market Active Portfolio Manager sidecar sync record if available locally."""
    target = pathlib.Path(log_path or DEFAULT_SIDECAR_LOG_PATH)
    if not target.is_file():
        return {"available": False, "log_path": str(target)}
    try:
        lines = [ln.strip() for ln in target.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
        if not lines:
            return {"available": False, "log_path": str(target)}
        latest = json.loads(lines[-1])
        return {
            "available": True,
            "log_path": str(target),
            "runs_logged": len(lines),
            "timestamp_et": latest.get("timestamp_et"),
            "market_open": bool(latest.get("market_open", False)),
            "total_equity": float(latest.get("total_equity", 0.0) or 0.0),
            "cash_balance": float(latest.get("cash_balance", 0.0) or 0.0),
            "total_invested": float(latest.get("total_invested", 0.0) or 0.0),
            "open_positions": int(latest.get("open_positions", 0) or 0),
            "portfolio_return_pct": float(latest.get("portfolio_return_pct", 0.0) or 0.0),
            "actions_taken": list(latest.get("actions_taken") or []),
        }
    except Exception as exc:
        return {"available": False, "log_path": str(target), "error": str(exc)[:150]}
