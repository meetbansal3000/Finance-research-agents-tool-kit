"""
tools/vercel_gateway.py - Vercel AI Gateway Client (Free Models Integration)
Connects to Vercel AI Gateway's OpenAI-compatible endpoint (`https://ai-gateway.vercel.sh/v1`)
using `AI_GATEWAY_API_KEY` stored locally in `.env` / `.streamlit/secrets.toml` (gitignored).
Strictly targets zero-cost (`$0`) free language models with graceful failover and
ProvanceLedger anchoring.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

import httpx
from openai import OpenAI

from tools.ledger import ProvenanceLedger

try:
    from dotenv import load_dotenv
    load_dotenv(override=False)
except Exception:
    pass


DEFAULT_VERCEL_GATEWAY_URL = "https://ai-gateway.vercel.sh/v1"

# Verified $0 / $0 language models available on Vercel AI Gateway
FREE_VERCEL_MODELS: List[str] = [
    "nvidia/nemotron-3.5-lightning-free",
    "reflection/beam-free",
    "reflection/beam",
    "recursive/flint-v1.0",
    "stealth/glyph-cluster",
]


def _resolve_vercel_key() -> str:
    val = (os.environ.get("AI_GATEWAY_API_KEY") or os.environ.get("VERCEL_AI_GATEWAY_API_KEY") or "").strip()
    if val:
        return val
    try:
        import streamlit as st
        for k in ("AI_GATEWAY_API_KEY", "VERCEL_AI_GATEWAY_API_KEY"):
            if k in st.secrets:
                sval = str(st.secrets[k] or "").strip()
                if sval:
                    return sval
    except Exception:
        pass
    return ""


class VercelAiGatewayClient:
    """Client for Vercel AI Gateway free ($0) language models."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        default_model: Optional[str] = None,
        timeout: float = 20.0,
    ):
        self.api_key = (api_key or _resolve_vercel_key()).strip()
        self.base_url = (
            base_url
            or os.environ.get("VERCEL_AI_GATEWAY_BASE_URL")
            or DEFAULT_VERCEL_GATEWAY_URL
        ).rstrip("/")
        env_model = (os.environ.get("VERCEL_FREE_MODEL") or "").strip()
        chosen = default_model or env_model or FREE_VERCEL_MODELS[0]
        # Keep model within verified free catalog if not explicitly overridden by caller
        self.default_model = chosen if chosen in FREE_VERCEL_MODELS else FREE_VERCEL_MODELS[0]
        self.timeout = timeout

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def get_masked_key(self) -> str:
        k = self.api_key
        if not k or len(k) < 12:
            return "NONE"
        return f"{k[:8]}...{k[-6:]}"

    def fetch_live_free_models(self) -> List[str]:
        """Query `/v1/models` on Vercel AI Gateway and filter to $0 input/output language models."""
        if not self.is_configured():
            return list(FREE_VERCEL_MODELS)
        try:
            resp = httpx.get(
                f"{self.base_url}/models",
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=10.0,
            )
            if resp.status_code != 200:
                return list(FREE_VERCEL_MODELS)
            items = resp.json().get("data", [])
            free_ids: List[str] = []
            for m in items:
                mid = str(m.get("id") or "")
                pricing = m.get("pricing") or {}
                inp = str(pricing.get("input") or pricing.get("prompt") or "")
                out = str(pricing.get("output") or pricing.get("completion") or "")
                if (inp in ("0", "0.0", "0.00") and out in ("0", "0.0", "0.00")) or ":free" in mid.lower():
                    if mid and mid not in free_ids:
                        free_ids.append(mid)
            return free_ids or list(FREE_VERCEL_MODELS)
        except Exception:
            return list(FREE_VERCEL_MODELS)

    def chat_completion(
        self,
        messages: List[Dict[str, str]],
        model: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 1024,
        ledger: Optional[ProvenanceLedger] = None,
        ticker: Optional[str] = None,
        task_label: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Execute chat completion across Vercel AI Gateway free models with graceful failover.
        Never raises on 403/429/network failures; returns structured status dictionary.
        """
        if not self.is_configured():
            return {
                "ok": False,
                "content": "",
                "model": self.default_model,
                "error": "AI_GATEWAY_API_KEY not configured.",
                "billing_verification_required": False,
            }

        target = model if (model and model in FREE_VERCEL_MODELS) else self.default_model
        candidates = [target] + [m for m in FREE_VERCEL_MODELS if m != target]
        last_err = ""
        billing_req = False

        client = OpenAI(base_url=self.base_url, api_key=self.api_key, timeout=self.timeout, max_retries=0)
        for m in candidates:
            try:
                comp = client.chat.completions.create(
                    model=m,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stream=False,
                )
                content = (comp.choices[0].message.content or "").strip() if comp.choices else ""
                if content:
                    if ledger is not None:
                        ledger.record(
                            tool="vercel.ai_gateway.chat_completion",
                            ticker=ticker,
                            inputs={"model": m, "task": task_label or "vercel_free_inference"},
                            output=content[:220],
                            raw_value=content,
                            source=f"Vercel AI Gateway ({m})",
                            source_tag="VERCEL_AI_GATEWAY_FREE",
                        )
                    return {
                        "ok": True,
                        "content": content,
                        "model": m,
                        "error": None,
                        "billing_verification_required": False,
                    }
            except Exception as exc:
                last_err = str(exc)
                if "credit card" in last_err.lower() or "403" in last_err:
                    billing_req = True
                    break  # Account-level billing card check applies to all models

        return {
            "ok": False,
            "content": "",
            "model": target,
            "error": last_err[:240],
            "billing_verification_required": billing_req,
        }
