"""
views/live_terminal_tab.py - Embedded Meridian V3 HTML5 Live Terminal Tab.

Provides direct access to the standalone FastAPI + Lightweight Charts v5
Meridian V3 Terminal inside the Meridian Streamlit workstation without
introducing any Streamlit dependency inside ``terminal/``.
"""

from __future__ import annotations

import html
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

import streamlit as st
import streamlit.components.v1 as components

from tools.auth_gate import build_handoff_url, is_auth_enabled

DEFAULT_CANDIDATE_URLS: Tuple[str, ...] = (
    "http://127.0.0.1:8080",
    "http://127.0.0.1:8085",
)
PROJECT_DIR = Path(__file__).resolve().parent.parent


def sanitize_terminal_url(raw_url: str, fallback: str = DEFAULT_CANDIDATE_URLS[0]) -> str:
    """Validate and normalize an http(s) terminal base URL."""
    candidate = (raw_url or "").strip().rstrip("/")
    if not candidate:
        return fallback
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return fallback
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")


def is_local_terminal_url(url: str) -> bool:
    """Return True only for loopback URLs safe for local uvicorn launch."""
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")


def probe_terminal_health(base_url: str, timeout: Optional[float] = None) -> Dict[str, Any]:
    """Query ``/api/health`` on the Meridian V3 terminal server."""
    clean_url = sanitize_terminal_url(base_url)
    effective_timeout = float(timeout) if timeout is not None else (0.6 if is_local_terminal_url(clean_url) else 2.5)
    health_url = f"{clean_url}/api/health"
    req = urllib.request.Request(health_url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=effective_timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            payload = json.loads(raw) if raw.strip() else {}
            if not isinstance(payload, dict):
                payload = {}
            return {
                "online": resp.status == 200,
                "url": clean_url,
                "status_code": resp.status,
                "payload": payload,
                "error": "",
            }
    except Exception as exc:
        return {
            "online": False,
            "url": clean_url,
            "status_code": None,
            "payload": {},
            "error": str(exc),
        }


def resolve_terminal_url(
    env_url: Optional[str] = None,
    candidates: Sequence[str] = DEFAULT_CANDIDATE_URLS,
    timeout: float = 0.4,
) -> Tuple[str, Dict[str, Any]]:
    """Auto-detect an active local Meridian V3 terminal or fall back to default."""
    configured = (env_url if env_url is not None else os.getenv("MERIDIAN_TERMINAL_URL", "")).strip()
    search_list = []
    if configured:
        search_list.append(sanitize_terminal_url(configured))
    for item in candidates:
        clean = sanitize_terminal_url(item)
        if clean not in search_list:
            search_list.append(clean)

    first_health: Optional[Dict[str, Any]] = None
    for url in search_list:
        probe_t = timeout if is_local_terminal_url(url) else max(float(timeout), 2.5)
        health = probe_terminal_health(url, timeout=probe_t)
        if first_health is None:
            first_health = health
        if health["online"]:
            return url, health

    fallback_url = search_list[0] if search_list else DEFAULT_CANDIDATE_URLS[0]
    return fallback_url, first_health or {
        "online": False,
        "url": fallback_url,
        "status_code": None,
        "payload": {},
        "error": "Terminal server unreachable",
    }


def start_local_terminal_server(base_url: str, *, sim_mode: bool = False) -> Tuple[bool, str]:
    """Launch ``uvicorn terminal.server:app`` locally on the target loopback port."""
    clean_url = sanitize_terminal_url(base_url)
    if not is_local_terminal_url(clean_url):
        return False, "Auto-start is restricted to local 127.0.0.1 / localhost URLs."

    parsed = urllib.parse.urlparse(clean_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8080

    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "terminal.server:app",
        "--host",
        host,
        "--port",
        str(port),
    ]
    env = os.environ.copy()
    if sim_mode:
        env["MERIDIAN_TERMINAL_SIM"] = "true"

    popen_kwargs: Dict[str, Any] = {
        "cwd": str(PROJECT_DIR),
        "env": env,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True

    try:
        subprocess.Popen(cmd, **popen_kwargs)
    except Exception as exc:
        return False, f"Failed to start terminal server: {exc}"

    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        health = probe_terminal_health(clean_url, timeout=0.4)
        if health["online"]:
            return True, f"Meridian V3 Terminal started on {clean_url}."
        time.sleep(0.25)
    return False, f"Launched server on {clean_url}, but /api/health did not respond within 4s."


def render_live_terminal_tab(*, active_ticker: str = "SPY", key_prefix: str = "") -> None:
    """Render the Meridian V3 HTML5 Live Terminal inside Streamlit."""
    st.markdown("### ◈ Meridian V3 Live Terminal")
    st.caption(
        "Pure HTML5 / Lightweight Charts v5 terminal backed by the $0 Data Hub, "
        "read-only Desk Risk Telemetry, and Cold-Path Research Bridge."
    )

    if "meridian_v3_terminal_url" not in st.session_state:
        detected_url, _ = resolve_terminal_url()
        st.session_state["meridian_v3_terminal_url"] = detected_url

    ctrl_url, ctrl_height, ctrl_refresh, ctrl_open = st.columns([3.4, 1.1, 0.9, 1.3])
    with ctrl_url:
        raw_input = st.text_input(
            "Terminal Endpoint",
            value=st.session_state["meridian_v3_terminal_url"],
            key=f"{key_prefix}meridian_v3_terminal_url_input",
            label_visibility="collapsed",
            help="Local or remote Meridian V3 FastAPI terminal URL (default: http://127.0.0.1:8080).",
        )
        terminal_url = sanitize_terminal_url(raw_input, fallback=st.session_state["meridian_v3_terminal_url"])
        st.session_state["meridian_v3_terminal_url"] = terminal_url
    with ctrl_height:
        iframe_height = st.selectbox(
            "Height",
            options=[780, 900, 1080],
            index=1,
            key=f"{key_prefix}meridian_v3_terminal_height",
            label_visibility="collapsed",
            format_func=lambda h: f"Height: {h}px",
        )
    with ctrl_refresh:
        if st.button("🔄 Sync", key=f"{key_prefix}meridian_v3_terminal_sync", width="stretch"):
            detected_url, _ = resolve_terminal_url(env_url=terminal_url)
            st.session_state["meridian_v3_terminal_url"] = detected_url
            st.rerun()
    embed_url = terminal_url
    if is_auth_enabled():
        auth_user = str(st.session_state.get("meridian_auth_user") or "").strip()
        if auth_user:
            # Reuse handoff URL across reruns until 60s before expiry so the iframe does not reload on every click
            cached = st.session_state.get("_meridian_terminal_handoff")
            now_ts = time.time()
            if (
                isinstance(cached, dict)
                and cached.get("base_url") == terminal_url
                and cached.get("user") == auth_user
                and float(cached.get("expires_at", 0.0)) - 60.0 > now_ts
                and cached.get("url")
            ):
                embed_url = str(cached["url"])
            else:
                embed_url = build_handoff_url(terminal_url, auth_user, ttl_seconds=300)
                st.session_state["_meridian_terminal_handoff"] = {
                    "base_url": terminal_url,
                    "user": auth_user,
                    "url": embed_url,
                    "expires_at": now_ts + 300.0,
                }

    with ctrl_open:
        st.link_button("↗ Open Full Screen", embed_url, width="stretch")

    health = probe_terminal_health(terminal_url)
    payload = health.get("payload") or {}

    if health["online"]:
        sim_mode = bool(payload.get("sim_mode", False))
        mode_badge = "SIM MODE" if sim_mode else "LIVE FEED"
        mode_color = "#F59E0B" if sim_mode else "#10B981"
        safe_url = html.escape(terminal_url, quote=True)
        safe_ticker = html.escape(str(active_ticker or "SPY"), quote=True)
        st.markdown(
            f"""
            <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:10px;
                        padding:8px 14px; border-radius:8px; background:rgba(13,18,28,0.85);
                        border:1px solid rgba(16,185,129,0.28); margin-bottom:10px; font-size:0.80rem;">
                <div>
                    <span style="color:#10B981; font-weight:700;">● TERMINAL ONLINE</span>
                    <span style="color:#94A3B8; margin-left:10px; font-family:var(--font-mono);">{safe_url}</span>
                    <span style="margin-left:10px; padding:2px 8px; border-radius:999px;
                                 background:rgba(255,255,255,0.06); color:{mode_color}; font-weight:700;
                                 font-family:var(--font-mono); font-size:0.72rem;">{mode_badge}</span>
                </div>
                <div style="color:#94A3B8; font-size:0.76rem;">
                    Tip: Press <code style="color:#F59E0B;">Ctrl+K</code> or <code style="color:#F59E0B;">/</code> inside the terminal and try
                    <code style="color:#E2E8F0;">{safe_ticker} GP</code>, <code style="color:#E2E8F0;">DESK</code>, or <code style="color:#E2E8F0;">MACRO</code>.
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
        components.iframe(src=embed_url, height=int(iframe_height), scrolling=True)
        return

    st.warning(
        f"Meridian V3 Terminal is not reachable at `{terminal_url}`. "
        "Start the local server below or update the endpoint URL if it is running on another port."
    )

    c_start_live, c_start_sim, c_spacer = st.columns([1.4, 1.4, 2.2])
    with c_start_live:
        if st.button(
            "▶ Start Local Terminal (Live)",
            key=f"{key_prefix}meridian_v3_start_live",
            disabled=not is_local_terminal_url(terminal_url),
            width="stretch",
        ):
            ok, msg = start_local_terminal_server(terminal_url, sim_mode=False)
            if ok:
                st.success(msg)
                st.rerun()
            else:
                st.error(msg)
    with c_start_sim:
        if st.button(
            "▶ Start Local Terminal (SIM 24/7)",
            key=f"{key_prefix}meridian_v3_start_sim",
            disabled=not is_local_terminal_url(terminal_url),
            width="stretch",
        ):
            ok, msg = start_local_terminal_server(terminal_url, sim_mode=True)
            if ok:
                st.success(msg)
                st.rerun()
            else:
                st.error(msg)

    parsed = urllib.parse.urlparse(terminal_url)
    launch_port = parsed.port or 8080
    st.code(
        f"uvicorn terminal.server:app --host 127.0.0.1 --port {launch_port}",
        language="powershell",
    )
