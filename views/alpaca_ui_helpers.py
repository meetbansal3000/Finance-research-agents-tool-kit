"""Shared cached Alpaca Paper UI helpers and environment alias normalization."""

from __future__ import annotations

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Any, Dict

try:
    import streamlit as st
except ImportError:  # pragma: no cover
    st = None  # type: ignore[assignment]

from tools.broker_client import AlpacaBrokerClient

DISCONNECTED_ALPACA_STATUSES = ("CONNECTION_ERROR", "SIMULATED_ACTIVE", "TIMEOUT")


def _cache_data_30s(fn):
    if st is not None and hasattr(st, "cache_data"):
        return st.cache_data(ttl=30, show_spinner=False)(fn)
    return fn


def normalize_alpaca_env_aliases() -> None:
    """Map ALPACA_API_KEY / ALPACA_SECRET_KEY / ALPACA_BASE_URL aliases cleanly to APCA_* (and vice-versa)."""
    apca_key = os.environ.get("APCA_API_KEY_ID", "").strip()
    alpaca_key = os.environ.get("ALPACA_API_KEY", "").strip()
    if not apca_key and alpaca_key:
        os.environ["APCA_API_KEY_ID"] = alpaca_key
    elif apca_key and not alpaca_key:
        os.environ["ALPACA_API_KEY"] = apca_key

    apca_sec = os.environ.get("APCA_API_SECRET_KEY", "").strip()
    alpaca_sec = os.environ.get("ALPACA_SECRET_KEY", "").strip()
    if not apca_sec and alpaca_sec:
        os.environ["APCA_API_SECRET_KEY"] = alpaca_sec
    elif apca_sec and not alpaca_sec:
        os.environ["ALPACA_SECRET_KEY"] = apca_sec

    apca_url = os.environ.get("APCA_API_BASE_URL", "").strip()
    alpaca_url = (
        os.environ.get("ALPACA_API_BASE_URL")
        or os.environ.get("ALPACA_BASE_URL")
        or ""
    ).strip()
    if not apca_url and alpaca_url:
        os.environ["APCA_API_BASE_URL"] = alpaca_url


def _unconfigured_snapshot(base_url: str = "") -> Dict[str, Any]:
    return {
        "configured": False,
        "connected": False,
        "status": "NOT_CONFIGURED",
        "broker": "Alpaca Paper",
        "equity_usd": 0.0,
        "cash_usd": 0.0,
        "buying_power_usd": 0.0,
        "base_url": base_url,
        "account": {"status": "NOT_CONFIGURED", "configured": False},
        "positions": [],
        "orders": [],
        "error": "",
    }


@_cache_data_30s
def _cached_fetch_alpaca_snapshot(
    env_fingerprint: str,
    include_positions: bool = False,
    include_orders: bool = False,
    timeout_seconds: float = 3.5,
) -> Dict[str, Any]:
    """Short-TTL (30s) cached Alpaca Paper account/positions/orders lookup with strict timeout."""
    del env_fingerprint  # Used purely as Streamlit cache-key discriminator
    client = AlpacaBrokerClient(is_paper=True)
    if not client.is_configured:
        return _unconfigured_snapshot(client.base_url)

    def _fetch() -> Dict[str, Any]:
        acct = client.get_account()
        status_u = str(acct.get("status") or "").upper()
        if status_u in DISCONNECTED_ALPACA_STATUSES:
            return {"account": acct, "positions": [], "orders": []}
        pos = client.get_positions() if include_positions else []
        orders = client.get_orders(status="open") if include_orders else []
        return {"account": acct, "positions": pos, "orders": orders}

    pool = ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(_fetch)
    try:
        res = fut.result(timeout=max(0.5, float(timeout_seconds)))
    except FuturesTimeoutError:
        pool.shutdown(wait=False, cancel_futures=True)
        return {
            "configured": True,
            "connected": False,
            "status": "TIMEOUT",
            "broker": "Alpaca Paper",
            "equity_usd": 0.0,
            "cash_usd": 0.0,
            "buying_power_usd": 0.0,
            "base_url": client.base_url,
            "account": {
                "status": "TIMEOUT",
                "configured": True,
                "equity_usd": 0.0,
                "cash_usd": 0.0,
                "buying_power_usd": 0.0,
            },
            "positions": [],
            "orders": [],
            "error": f"Timed out after {float(timeout_seconds):.1f}s",
        }
    except Exception as exc:
        pool.shutdown(wait=False, cancel_futures=True)
        return {
            "configured": True,
            "connected": False,
            "status": "CONNECTION_ERROR",
            "broker": "Alpaca Paper",
            "equity_usd": 0.0,
            "cash_usd": 0.0,
            "buying_power_usd": 0.0,
            "base_url": client.base_url,
            "account": {
                "status": "CONNECTION_ERROR",
                "configured": True,
                "equity_usd": 0.0,
                "cash_usd": 0.0,
                "buying_power_usd": 0.0,
            },
            "positions": [],
            "orders": [],
            "error": str(exc),
        }
    finally:
        pool.shutdown(wait=False)

    acct = res.get("account") or {}
    raw_status = str(acct.get("status") or "UNKNOWN").upper()
    is_connected = bool(acct.get("configured", True)) and raw_status not in DISCONNECTED_ALPACA_STATUSES
    return {
        "configured": True,
        "connected": is_connected,
        "status": raw_status,
        "broker": str(acct.get("broker") or "Alpaca Markets"),
        "equity_usd": float(acct.get("equity_usd") or 0.0),
        "cash_usd": float(acct.get("cash_usd") or 0.0),
        "buying_power_usd": float(acct.get("buying_power_usd") or 0.0),
        "base_url": client.base_url,
        "account": acct if is_connected else {**acct, "status": raw_status},
        "positions": list(res.get("positions") or []) if is_connected else [],
        "orders": list(res.get("orders") or []) if is_connected else [],
        "error": str(acct.get("error") or ""),
    }


def get_alpaca_paper_snapshot(
    *,
    include_positions: bool = False,
    include_orders: bool = False,
    timeout_seconds: float = 3.5,
) -> Dict[str, Any]:
    """Return cached live Alpaca Paper snapshot without network calls when credentials are absent."""
    normalize_alpaca_env_aliases()
    client = AlpacaBrokerClient(is_paper=True)
    if not client.is_configured:
        return _unconfigured_snapshot(client.base_url)
    sig_src = f"{client.api_key}:{client.secret_key}:{client.base_url}"
    env_fp = hashlib.sha256(sig_src.encode("utf-8")).hexdigest()[:12]
    return _cached_fetch_alpaca_snapshot(
        env_fp,
        include_positions=include_positions,
        include_orders=include_orders,
        timeout_seconds=timeout_seconds,
    )


def clear_alpaca_paper_cache() -> None:
    """Invalidate the shared 30s Alpaca Paper UI cache across all dashboard views."""
    if hasattr(_cached_fetch_alpaca_snapshot, "clear"):
        try:
            _cached_fetch_alpaca_snapshot.clear()
        except Exception:
            pass
