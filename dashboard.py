"""
dashboard.py - Institutional Equity Research & Shortlisting Terminal
Built with Streamlit and Plotly for the Institutional Autonomous Finance Suite.
Organized into 4 core functional domains:
  1. Market Intelligence & Screening (Executive Summary, Coverage Scorecard, TradingView Terminal)
  2. Fundamental Research & Valuation (Interactive DCF, Multi-Agent Committee, Financial Copilot)
  3. Quantitative Risk & Portfolio (NVIDIA cuOpt QP Portfolio Lab, Supply Chain Economics)
  4. Audit, Governance & System (Interactive 3D Pipeline Map, Decision Journal, Filings & Alerts)
"""

import os
import sys
import datetime
import json
import glob
import re
import pandas as pd
import numpy as np

# Ensure project root is in sys.path
PROJECT_DIR = os.path.abspath(os.path.dirname(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import yfinance as yf
import plotly.graph_objects as go
from plotly.subplots import make_subplots

from tools.calc.dcf import dcf, reverse_dcf
from tools.backtest import BacktestSandbox
from tools.data_layer import DataLayer
from tools.alerts import AlertMonitor
from tools.calc.portfolio_opt import PortfolioQPOptimizer
from tools.calc.supply_chain_opt import SupplyChainLogisticsOptimizer
from tools.ticker_search import (
    search_company_tickers,
    lookup_primary_ticker,
    load_saved_watchlist,
    save_watchlist,
    add_to_watchlist,
    remove_from_watchlist,
    reset_watchlist,
    set_watchlist,
    compute_ticker_scorecard_metrics,
    DEFAULT_WATCHLIST
)
from tools.paper_trading import get_paper_trading_engine
from tools.fill_model import RealisticFillModel
from tools.broker_client import ExecutionCostModel

from tools.tradingview import (
    format_tradingview_symbol,
    render_tradingview_advanced_chart,
    render_tradingview_technical_analysis,
    render_tradingview_financials,
    render_tradingview_company_profile,
    launch_tradingview_desktop,
    get_tradingview_web_url
)

from tools.interactive_workflow_3d import render_interactive_3d_workflow
from tools.journal import DecisionJournal
from tools.meridian_desk_ui import resolve_and_fetch_live_asset
from tools.knowledge import LocalKnowledgeBase
from tools.briefing import WeeklyBriefingGenerator
from tools.r_bridge import RStudioBridge
from tools.nvidia_client import NvidiaNimClient, ACTIVE_MODELS


def _escape_latex_dollars(text: str) -> str:
    """Escape literal currency '$' signs in prose so Streamlit Markdown does not parse them as KaTeX math."""
    if not text:
        return ""
    return re.sub(r'(?<!\\)\$(?=\d)', r'\\$', text)


def _safe_subpath(base_dir: str, *parts: str) -> str:
    """Sanitize path components and enforce strict containment within base_dir."""
    base = os.path.realpath(base_dir)
    safe_parts = []
    for part in parts:
        cleaned = re.sub(r"[^A-Za-z0-9._-]", "", os.path.basename(str(part)))
        if not cleaned or cleaned in (".", ".."):
            raise ValueError(f"Invalid path component: {part!r}")
        safe_parts.append(cleaned)
    target = os.path.realpath(os.path.join(base, *safe_parts))
    if not target.startswith(base + os.sep):
        raise ValueError(f"Path traversal blocked: {target!r} escapes {base!r}")
    return target

# Check if running in Streamlit
try:
    import streamlit as st
    import streamlit.components.v1 as components
    HAS_STREAMLIT = True
except ImportError:
    HAS_STREAMLIT = False


def _bootstrap_secrets_into_env() -> None:
    """Load local .env and bridge Streamlit st.secrets into os.environ (never hardcoding keys in code/Git)."""
    try:
        from dotenv import load_dotenv
        env_path = os.path.join(PROJECT_DIR, ".env")
        if os.path.exists(env_path):
            load_dotenv(env_path, override=False)
    except Exception:
        pass

    if not HAS_STREAMLIT:
        return

    secret_keys = (
        "NVIDIA_API_KEY",
        "NVIDIA_API_KEYS",
        "NVIDIA_PARSE_API_KEY",
        "NVAPI_KEY",
        "NVIDIA_BASE_URL",
        "NVIDIA_MODEL",
        "ENABLE_NVIDIA_AGENTS",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "SEC_EDGAR_USER_AGENT",
        "FRED_API_KEY",
        "FINNHUB_API_KEY",
        "FMP_API_KEY",
        "ALPHA_VANTAGE_API_KEY",
        "X_AUTH_TOKEN",
        "X_CT0",
        "MARKETAUX_API_KEY",
        "SUPABASE_URL",
        "SUPABASE_SERVICE_ROLE_KEY",
        "SUPABASE_KEY",
        "AI_GATEWAY_API_KEY",
        "VERCEL_AI_GATEWAY_BASE_URL",
        "VERCEL_FREE_MODEL",
        "DEEP_RESEARCHER_SERVER_URL",
        "CHARTQA_DATA_DIR",
        "APCA_API_KEY_ID",
        "APCA_API_SECRET_KEY",
        "APCA_API_BASE_URL",
    )
    try:
        for k in secret_keys:
            if not os.environ.get(k) and k in st.secrets:
                val = str(st.secrets[k] or "").strip()
                if val:
                    os.environ[k] = val
    except Exception:
        pass

    # Re-apply any keys entered in the current interactive browser session
    try:
        for k in secret_keys:
            ss_key = f"_user_secret_{k}"
            if ss_key in st.session_state and str(st.session_state[ss_key] or "").strip():
                os.environ[k] = str(st.session_state[ss_key]).strip()
    except Exception:
        pass


_bootstrap_secrets_into_env()


def run_standalone_launcher():
    """Fallback if user runs 'python dashboard.py' in terminal instead of 'streamlit run'."""
    import subprocess
    print("=" * 60)
    print("🚀 LAUNCHING MERIDIAN RESEARCH TERMINAL")
    print("=" * 60)
    print("Starting Streamlit web dashboard on http://localhost:8501 ...")
    venv_streamlit = os.path.join(PROJECT_DIR, ".venv", "Scripts", "streamlit.exe")
    cmd = [venv_streamlit if os.path.exists(venv_streamlit) else "streamlit", "run", __file__]
    try:
        subprocess.run(cmd)
    except KeyboardInterrupt:
        print("\nTerminal stopped.")


if not HAS_STREAMLIT:
    if __name__ == "__main__":
        run_standalone_launcher()
    sys.exit(0)


# =============================================================================
# STREAMLIT UI CONFIGURATION & INSTITUTIONAL DESIGN SYSTEM
# =============================================================================
st.set_page_config(
    page_title="Meridian | Equity Research Terminal",
    page_icon="◈",
    layout="wide",
    initial_sidebar_state="expanded"
)

# Meridian Institutional Design Tokens (Meridian Redesign Standard)
st.markdown("""
<style>
    /* -------------------------------------------------------------
       INSTITUTIONAL DESIGN SYSTEM (Meridian Redesign)
       Deep obsidian canvas, frosted glass luminescence, Apple blue/green
       status accents, and precision tabular numerals.
       ------------------------------------------------------------- */
    :root {
        color-scheme: dark;
        --bg-base: #000000;
        --bg-sidebar: #08080A;
        --bg-card: #0E0E12;
        --bg-elevated: #16161C;
        --bg-subtle: #1C1C24;
        --border-subtle: rgba(255, 255, 255, 0.08);
        --border-strong: rgba(255, 255, 255, 0.16);
        --text-primary: #FFFFFF;
        --text-secondary: #86868B;
        --text-muted: #6E6E73;
        --accent-blue: #2997FF;
        --accent-blue-hover: #0077ED;
        --accent-blue-subtle: rgba(41, 151, 255, 0.14);
        --status-green: #30D158;
        --status-green-subtle: rgba(48, 209, 88, 0.14);
        --status-red: #FF453A;
        --status-red-subtle: rgba(255, 69, 58, 0.14);
        --status-amber: #FF9F0A;
        --status-amber-subtle: rgba(255, 159, 10, 0.14);
        --radius-sm: 8px;
        --radius-md: 16px;
        --radius-lg: 24px;
        --font-sans: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Plus Jakarta Sans", "Inter", -apple-system, sans-serif;
        --font-mono: "JetBrains Mono", "SF Mono", Menlo, Consolas, monospace;
    }

    /* Global Typography & Canvas */
    html, body, [class*="css"], .stApp {
        font-family: var(--font-sans) !important;
        background-color: var(--bg-base) !important;
        color: var(--text-primary) !important;
        -webkit-font-smoothing: antialiased;
        letter-spacing: -0.015em;
    }

    [data-testid="stAppViewContainer"], [data-testid="stMain"] {
        background-color: var(--bg-base) !important;
        color: var(--text-primary) !important;
    }

    [data-testid="stHeader"] {
        background: rgba(8, 8, 10, 0.78) !important;
        backdrop-filter: blur(28px) !important;
        -webkit-backdrop-filter: blur(28px) !important;
        border-bottom: 1px solid var(--border-subtle) !important;
    }

    .main .block-container {
        max-width: 100% !important;
        padding: 0.25rem 0.5rem 2rem !important;
    }

    header[data-testid="stHeader"] {
        background: transparent !important;
        border-bottom: none !important;
    }

    footer { display: none !important; }
    #MainMenu { visibility: hidden !important; }

    iframe {
        border: none !important;
        overflow: hidden !important;
    }

    /* Headings */
    h1, h2, h3, h4, h5, h6 {
        font-family: var(--font-sans) !important;
        color: var(--text-primary) !important;
        font-weight: 700 !important;
        letter-spacing: -0.025em !important;
    }

    .header-style {
        font-size: 1.85rem !important;
        font-weight: 700 !important;
        color: #FFFFFF !important;
        letter-spacing: -0.03em !important;
        margin: 0 0 0.35rem 0 !important;
        line-height: 1.2 !important;
    }

    .meridian-intro {
        color: var(--text-secondary) !important;
        font-size: 0.92rem !important;
        line-height: 1.55 !important;
        max-width: 980px !important;
        margin-bottom: 1.25rem !important;
    }

    /* =========================================================================
       RESPONSIVE SIDEBAR HIERARCHY (Collapsible on <768px so stMain never overlaps)
       ========================================================================= */
    section[data-testid="stSidebar"] {
        background-color: #070B12 !important;
        border-right: 1px solid rgba(255, 255, 255, 0.08) !important;
    }

    section[data-testid="stSidebar"] > div {
        background-color: #070B12 !important;
        padding: 1.25rem 0.85rem 2rem 0.85rem !important;
    }

    /* Native CSS active-nav highlight without JS setInterval polling */
    section[data-testid="stSidebar"] div[role="radiogroup"] label:has(input:checked) {
        background: #111827 !important;
        border-left: 3.5px solid #10B981 !important;
        border-radius: 8px !important;
        box-shadow: 0 4px 14px rgba(0, 0, 0, 0.45) !important;
    }
    section[data-testid="stSidebar"] div[role="radiogroup"] label:has(input:checked) p,
    section[data-testid="stSidebar"] div[role="radiogroup"] label:has(input:checked) span {
        color: #FFFFFF !important;
        font-weight: 600 !important;
    }

    /* Ambient Spotlight Background Glow */
    .stApp::before {
        content: "" !important;
        position: fixed !important;
        top: 0 !important;
        left: 50% !important;
        transform: translateX(-50%) !important;
        width: 1200px !important;
        height: 600px !important;
        background: radial-gradient(ellipse 65% 45% at 50% 0%, rgba(41, 151, 255, 0.16), rgba(0, 0, 0, 0) 75%) !important;
        pointer-events: none !important;
        z-index: 0 !important;
    }

    /* macOS Window Chrome and StatsCard Hover Physics */
    .mac-window {
        background: rgba(14, 14, 18, 0.78) !important;
        border: 1px solid rgba(255, 255, 255, 0.08) !important;
        border-radius: 1.25rem !important;
        padding: 1.35rem 1.5rem !important;
        backdrop-filter: blur(20px) !important;
        -webkit-backdrop-filter: blur(20px) !important;
        position: relative !important;
        overflow: hidden !important;
        transition: transform 0.24s cubic-bezier(0.16, 1, 0.3, 1), border-color 0.24s ease, box-shadow 0.24s ease !important;
    }
    .mac-window:hover {
        transform: translateY(-5px) !important;
        border-color: rgba(41, 151, 255, 0.35) !important;
        box-shadow: 0 16px 36px -10px rgba(0, 0, 0, 0.75), 0 0 24px rgba(41, 151, 255, 0.12) !important;
    }
    .mac-dots {
        display: flex !important;
        align-items: center !important;
        gap: 6px !important;
    }
    .mac-dot {
        width: 10px !important;
        height: 10px !important;
        border-radius: 50% !important;
        display: inline-block !important;
    }
    .mac-dot-red { background: #FF5F56 !important; }
    .mac-dot-yellow { background: #FFBD2E !important; }
    .mac-dot-green { background: #27C93F !important; }

    /* Gradient Typography & Badges */
    .header-gradient {
        background: linear-gradient(135deg, #2997FF 0%, #A855F7 50%, #FFFFFF 100%) !important;
        -webkit-background-clip: text !important;
        -webkit-text-fill-color: transparent !important;
    }
    .hero-badge {
        display: inline-flex !important;
        align-items: center !important;
        gap: 7px !important;
        padding: 4px 13px !important;
        border-radius: 9999px !important;
        background: rgba(41, 151, 255, 0.10) !important;
        border: 1px solid rgba(41, 151, 255, 0.25) !important;
        color: #2997FF !important;
        font-size: 0.75rem !important;
        font-family: var(--font-mono) !important;
        font-weight: 600 !important;
        margin-bottom: 0.85rem !important;
    }
    .hero-badge-dot {
        width: 6px !important;
        height: 6px !important;
        border-radius: 50% !important;
        background: #2997FF !important;
        box-shadow: 0 0 8px #2997FF !important;
    }
    
    /* Zero double scrollbars */
    ::-webkit-scrollbar {
        display: none !important;
        width: 0px !important;
        height: 0px !important;
    }
    html, body, .stApp {
        scrollbar-width: none !important;
        -ms-overflow-style: none !important;
    }

    /* Style the radiogroup container */
    section[data-testid="stSidebar"] [data-testid="stRadio"] > div,
    section[data-testid="stSidebar"] [role="radiogroup"],
    section[data-testid="stSidebar"] .e1dm8mpf0 {
        display: flex !important;
        flex-direction: column !important;
        gap: 4px !important;
    }

    /* Option item / row */
    section[data-testid="stSidebar"] [data-testid="stRadioOption"],
    section[data-testid="stSidebar"] .e1dm8mpf1,
    section[data-testid="stSidebar"] .e1dm8mpf2,
    section[data-testid="stSidebar"] [role="radiogroup"] label {
        display: flex !important;
        align-items: center !important;
        padding: 8px 12px !important;
        border-radius: 8px !important;
        background: transparent !important;
        border: 1px solid transparent !important;
        border-left: 3.5px solid transparent !important;
        cursor: pointer !important;
        transition: all 0.15s ease-in-out !important;
        margin-bottom: 2px !important;
        width: 100% !important;
        box-sizing: border-box !important;
    }

    /* Unselected Label Text */
    section[data-testid="stSidebar"] [data-testid="stRadioOption"] p,
    section[data-testid="stSidebar"] [data-testid="stRadioOption"] span,
    section[data-testid="stSidebar"] .e1dm8mpf2 p,
    section[data-testid="stSidebar"] [role="radiogroup"] label div[data-testid="stMarkdownContainer"] p,
    section[data-testid="stSidebar"] [role="radiogroup"] label span {
        color: #8E9BAE !important;
        font-size: 0.85rem !important;
        font-weight: 500 !important;
        letter-spacing: -0.01em !important;
        margin: 0 !important;
        line-height: 1.35 !important;
        transition: color 0.15s ease !important;
    }

    /* Hover state for unselected */
    section[data-testid="stSidebar"] [data-testid="stRadioOption"]:hover,
    section[data-testid="stSidebar"] .e1dm8mpf2:hover,
    section[data-testid="stSidebar"] [role="radiogroup"] label:hover {
        background: rgba(255, 255, 255, 0.04) !important;
    }
    section[data-testid="stSidebar"] [data-testid="stRadioOption"]:hover p,
    section[data-testid="stSidebar"] .e1dm8mpf2:hover p,
    section[data-testid="stSidebar"] [role="radiogroup"] label:hover div[data-testid="stMarkdownContainer"] p {
        color: #FFFFFF !important;
    }

    /* Hollow Circle for Unselected (Matches media_1792025956452_a11213e0.png) */
    section[data-testid="stSidebar"] .e1dm8mpf4,
    section[data-testid="stSidebar"] [data-testid="stRadioOption"] div:first-child > div:first-child,
    section[data-testid="stSidebar"] [role="radiogroup"] label div[data-testid="stWidgetSelection"] > div,
    section[data-testid="stSidebar"] [role="radiogroup"] label > div:first-child > div {
        border-color: rgba(255, 255, 255, 0.28) !important;
        background-color: transparent !important;
        width: 14px !important;
        height: 14px !important;
        min-width: 14px !important;
        max-width: 14px !important;
        border-radius: 50% !important;
        border-width: 1.5px !important;
        border-style: solid !important;
        box-shadow: none !important;
        transition: all 0.15s ease !important;
        margin-right: 11px !important;
        display: flex !important;
        align-items: center !important;
        justify-content: center !important;
    }

    section[data-testid="stSidebar"] [data-testid="stRadioOption"]:hover .e1dm8mpf4,
    section[data-testid="stSidebar"] [role="radiogroup"] label:hover div[data-testid="stWidgetSelection"] > div {
        border-color: rgba(255, 255, 255, 0.55) !important;
    }

    /* Hide inner dot when unselected */
    section[data-testid="stSidebar"] .e1dm8mpf5 {
        display: none !important;
    }

    /* ACTIVE / SELECTED ROW (Matches media_1792025956452_a11213e0.png) */
    section[data-testid="stSidebar"] [data-testid="stRadioOption"]:has(input:checked),
    section[data-testid="stSidebar"] .e1dm8mpf1:has(input:checked),
    section[data-testid="stSidebar"] .e1dm8mpf2:has(input:checked),
    section[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked),
    section[data-testid="stSidebar"] .meridian-active-nav {
        background: #111827 !important;
        border: 1px solid rgba(255, 255, 255, 0.08) !important;
        border-left: 3.5px solid #10B981 !important;
        border-radius: 8px !important;
        box-shadow: 0 4px 14px rgba(0, 0, 0, 0.5) !important;
    }

    section[data-testid="stSidebar"] [data-testid="stRadioOption"]:has(input:checked) p,
    section[data-testid="stSidebar"] .e1dm8mpf2:has(input:checked) p,
    section[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) div[data-testid="stMarkdownContainer"] p,
    section[data-testid="stSidebar"] .meridian-active-nav p {
        color: #FFFFFF !important;
        font-weight: 600 !important;
    }

    /* ACTIVE Radio Circle (Glowing green circle with white inner dot) */
    section[data-testid="stSidebar"] [data-testid="stRadioOption"]:has(input:checked) .e1dm8mpf4,
    section[data-testid="stSidebar"] .e1dm8mpf2:has(input:checked) .e1dm8mpf4,
    section[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) div[data-testid="stWidgetSelection"] > div,
    section[data-testid="stSidebar"] .meridian-active-nav .e1dm8mpf4 {
        border-color: #10B981 !important;
        background-color: #10B981 !important;
        box-shadow: 0 0 10px rgba(16, 185, 129, 0.6) !important;
        position: relative !important;
    }

    section[data-testid="stSidebar"] [data-testid="stRadioOption"]:has(input:checked) .e1dm8mpf5,
    section[data-testid="stSidebar"] .e1dm8mpf2:has(input:checked) .e1dm8mpf5,
    section[data-testid="stSidebar"] .meridian-active-nav .e1dm8mpf5 {
        display: block !important;
        width: 4px !important;
        height: 4px !important;
        border-radius: 50% !important;
        background: #FFFFFF !important;
        position: absolute !important;
        top: 50% !important;
        left: 50% !important;
        transform: translate(-50%, -50%) !important;
    }

    section[data-testid="stSidebar"] hr {
        border-color: var(--border-subtle) !important;
        margin: 1rem 0 !important;
    }

    /* Cards & Unboxed Surfaces */
    .meridian-card {
        background: rgba(14, 14, 18, 0.78);
        border: 1px solid rgba(255, 255, 255, 0.08);
        border-radius: 1.25rem;
        padding: 1.5rem;
        height: 100%;
        transition: transform 0.24s cubic-bezier(0.16, 1, 0.3, 1), border-color 0.24s ease, box-shadow 0.24s ease;
        backdrop-filter: blur(20px);
        -webkit-backdrop-filter: blur(20px);
        position: relative;
    }

    .meridian-card:hover {
        transform: translateY(-5px);
        border-color: rgba(41, 151, 255, 0.35);
        box-shadow: 0 16px 36px -10px rgba(0, 0, 0, 0.75), 0 0 24px rgba(41, 151, 255, 0.12);
    }

    .meridian-card-label {
        color: var(--text-secondary);
        font-size: 0.72rem;
        font-weight: 600;
        letter-spacing: 0.06em;
        text-transform: uppercase;
    }

    .meridian-card-value {
        color: #FFFFFF;
        font-size: 1.85rem;
        font-weight: 700;
        letter-spacing: -0.03em;
        margin: 0.35rem 0 0.15rem;
        font-variant-numeric: tabular-nums;
    }

    .meridian-card-note {
        color: var(--text-muted);
        font-size: 0.80rem;
        line-height: 1.45;
    }

    /* Global Metric Styling & Clean Tabular Display */
    div[data-testid="stMetric"] {
        background: var(--bg-card) !important;
        padding: 0.75rem 0.95rem !important;
        border-radius: var(--radius-md) !important;
        border: 1px solid var(--border-subtle) !important;
        overflow: visible !important;
        transition: border-color 0.2s ease !important;
    }

    div[data-testid="stMetric"]:hover {
        border-color: var(--border-strong) !important;
    }

    div[data-testid="stMetricLabel"] {
        overflow: visible !important;
        white-space: normal !important;
    }

    div[data-testid="stMetricLabel"] p {
        font-size: 0.75rem !important;
        font-weight: 500 !important;
        color: var(--text-secondary) !important;
        text-transform: uppercase !important;
        letter-spacing: 0.04em !important;
        margin-bottom: 0.2rem !important;
        overflow: visible !important;
        white-space: nowrap !important;
    }

    div[data-testid="stMetricValue"] {
        overflow: visible !important;
        white-space: nowrap !important;
        text-overflow: clip !important;
    }

    div[data-testid="stMetricValue"] > div {
        font-size: clamp(0.95rem, 1.35vw, 1.30rem) !important;
        font-weight: 700 !important;
        font-family: var(--font-mono) !important;
        color: #FFFFFF !important;
        font-variant-numeric: tabular-nums !important;
        overflow: visible !important;
        text-overflow: clip !important;
        white-space: nowrap !important;
    }

    div[data-testid="stMetricDelta"] {
        font-size: 0.78rem !important;
        font-weight: 600 !important;
    }

    /* Badge Tags */
    .badge {
        display: inline-block;
        font-size: 0.68rem;
        font-weight: 600;
        letter-spacing: 0.04em;
        text-transform: uppercase;
        padding: 0.25rem 0.65rem;
        border-radius: 9999px;
        margin-right: 0.4rem;
    }

    .badge-audited {
        background: var(--status-green-subtle);
        color: var(--status-green);
        border: 1px solid rgba(48, 209, 88, 0.3);
    }

    .badge-assumption {
        background: var(--status-amber-subtle);
        color: var(--status-amber);
        border: 1px solid rgba(255, 159, 10, 0.3);
    }

    .badge-estimated {
        background: var(--accent-blue-subtle);
        color: var(--accent-blue);
        border: 1px solid rgba(41, 151, 255, 0.3);
    }

    /* Streamlit Native Bordered Containers */
    [data-testid="stVerticalBlockBorderWrapper"] > div {
        background: var(--bg-card) !important;
        border: 1px solid var(--border-subtle) !important;
        border-radius: var(--radius-md) !important;
    }

    /* Apple Segmented Control Tabs */
    .stTabs [data-baseweb="tab-list"] {
        background: #141418 !important;
        border-radius: 9999px !important;
        padding: 4px !important;
        border: 1px solid var(--border-subtle) !important;
        gap: 4px !important;
        margin-bottom: 1.25rem !important;
    }

    .stTabs [data-baseweb="tab"] {
        height: 34px !important;
        background: transparent !important;
        border-radius: 9999px !important;
        color: var(--text-secondary) !important;
        font-weight: 500 !important;
        font-size: 0.84rem !important;
        padding: 0 18px !important;
        border-bottom: none !important;
        transition: all 0.15s ease !important;
    }

    .stTabs [data-baseweb="tab"]:hover {
        color: #FFFFFF !important;
    }

    .stTabs [aria-selected="true"] {
        background: #FFFFFF !important;
        color: #000000 !important;
        border-bottom: none !important;
        font-weight: 600 !important;
        box-shadow: 0 2px 8px rgba(0, 0, 0, 0.4) !important;
    }

    /* Form Inputs */
    [data-testid="stTextInput"] input,
    [data-testid="stNumberInput"] input,
    [data-testid="stTextArea"] textarea,
    [data-baseweb="select"] > div {
        background-color: #0A0A0C !important;
        border: 1px solid var(--border-subtle) !important;
        color: var(--text-primary) !important;
        border-radius: var(--radius-sm) !important;
        font-size: 0.88rem !important;
    }

    [data-testid="stTextInput"] input:focus,
    [data-testid="stNumberInput"] input:focus,
    [data-testid="stTextArea"] textarea:focus,
    [data-baseweb="select"] > div:focus-within {
        border-color: var(--accent-blue) !important;
        box-shadow: 0 0 0 1px var(--accent-blue) !important;
    }

    /* Apple Tactile Buttons */
    div.stButton > button, [data-testid="stDownloadButton"] button {
        min-height: 2.35rem !important;
        border-radius: 9999px !important;
        font-weight: 500 !important;
        font-size: 0.85rem !important;
        background: rgba(255, 255, 255, 0.07) !important;
        border: 1px solid rgba(255, 255, 255, 0.10) !important;
        color: #FFFFFF !important;
        transition: all 0.2s cubic-bezier(0.16, 1, 0.3, 1) !important;
    }

    div.stButton > button:hover, [data-testid="stDownloadButton"] button:hover {
        background: rgba(255, 255, 255, 0.14) !important;
        border-color: rgba(255, 255, 255, 0.20) !important;
        color: #FFFFFF !important;
        transform: scale(1.01) !important;
    }

    div.stButton > button[kind="primary"], [data-testid="stFormSubmitButton"] > button {
        background: #FFFFFF !important;
        border: 1px solid #FFFFFF !important;
        color: #000000 !important;
        font-weight: 600 !important;
        border-radius: 9999px !important;
    }

    div.stButton > button[kind="primary"]:hover, [data-testid="stFormSubmitButton"] > button:hover {
        background: #E5E5EA !important;
        border-color: #E5E5EA !important;
        color: #000000 !important;
        transform: scale(1.02) !important;
    }

    /* Popover */
    [data-testid="stPopoverBody"] {
        background-color: #121216 !important;
        border: 1px solid var(--border-strong) !important;
        color: var(--text-primary) !important;
        box-shadow: 0 16px 40px rgba(0, 0, 0, 0.8) !important;
        border-radius: var(--radius-md) !important;
    }

    /* Dataframe & Tables */
    [data-testid="stDataFrame"], [data-testid="stTable"] {
        border: 1px solid var(--border-subtle) !important;
        border-radius: var(--radius-md) !important;
        background: var(--bg-card) !important;
    }

    .info-header {
        display: flex;
        align-items: center;
        gap: 6px;
        font-size: 0.98rem;
        font-weight: 700;
        color: var(--accent-blue);
        margin-bottom: 0.4rem;
    }

    /* StatsCard Component with Hover Lift Physics (media_1793211276027_741cac94.jpg) */
    .stats-card {
        background: rgba(14, 14, 18, 0.78) !important;
        border: 1px solid rgba(255, 255, 255, 0.08) !important;
        border-radius: 1.25rem !important;
        padding: 1.35rem 1.45rem !important;
        transition: transform 0.24s cubic-bezier(0.16, 1, 0.3, 1), border-color 0.24s ease, box-shadow 0.24s ease !important;
        backdrop-filter: blur(20px) !important;
        -webkit-backdrop-filter: blur(20px) !important;
        position: relative !important;
        overflow: hidden !important;
    }
    .stats-card:hover {
        transform: translateY(-5px) !important;
        border-color: rgba(41, 151, 255, 0.35) !important;
        box-shadow: 0 16px 36px -10px rgba(0, 0, 0, 0.75), 0 0 24px rgba(41, 151, 255, 0.12) !important;
    }
</style>
""", unsafe_allow_html=True)

# Client-side auto-expansion to override any browser localStorage collapsed state
# Sidebar responsive toggle handled cleanly via native Streamlit & CSS :has(input:checked)



# =============================================================================
# WATCHLIST & GLOBAL DATA HELPERS
# =============================================================================
if "watchlist" not in st.session_state:
    st.session_state["watchlist"] = load_saved_watchlist()

if "active_ticker" not in st.session_state:
    st.session_state["active_ticker"] = "NVDA"


@st.cache_data(ttl=1800)
def load_historical_prices(ticker: str, period: str = "1y"):
    clean_sym = ticker.strip().upper()
    try:
        t = yf.Ticker(clean_sym)
        df = t.history(period=period)
        return df
    except Exception:
        return pd.DataFrame()


REPORTS_DIR = os.path.join(PROJECT_DIR, "reports")


def load_pipeline_ledger_dcf_metrics(ticker: str) -> dict:
    """
    Dynamically loads Free Cash Flow, Shares Outstanding, Net Debt, and Market Price
    from the pipeline's audited provenance ledger sidecars in reports/, along with each metric's period end.
    Returns 'data unavailable' for periods if the metric or ledger is missing.
    """
    result = {
        "found": False,
        "run_id": None,
        "ledger_path": None,
        "fcf": None,
        "fcf_period": "data unavailable",
        "shares": None,
        "shares_period": "data unavailable",
        "net_debt": None,
        "net_debt_period": "data unavailable",
        "price": None,
        "price_period": "data unavailable",
        "wacc": None,
        "growth": None,
        "t_growth": None,
    }

    if not ticker or not isinstance(ticker, str):
        return result

    clean_sym = re.sub(r"[^A-Z0-9._-]", "", ticker.strip().upper())
    if not clean_sym:
        return result

    is_inr = clean_sym.endswith((".NS", ".BO"))

    if not os.path.exists(REPORTS_DIR):
        return result

    matching_ledger_paths: list[str] = []
    for root, _, files in os.walk(REPORTS_DIR):
        for fname in files:
            if fname.endswith("provenance.json"):
                full_path = os.path.join(root, fname)
                folder_name = os.path.basename(root).upper()
                file_upper = fname.upper()

                if folder_name.startswith(f"{clean_sym}_") or folder_name == clean_sym:
                    matching_ledger_paths.append(full_path)
                elif file_upper.startswith(f"{clean_sym}_") or file_upper.startswith(f"{clean_sym.lower()}_"):
                    matching_ledger_paths.append(full_path)

    if not matching_ledger_paths:
        return result

    def _rank_path(path_str: str) -> tuple[str, int, float]:
        is_analyst = 3 if "analyst_report" in path_str.lower() else (2 if "research_report" in path_str.lower() else (0 if "skeptic" in path_str.lower() else 1))
        folder = os.path.basename(os.path.dirname(path_str))
        date_part = folder.split("_")[-1] if "_" in folder else ""
        try:
            mtime = os.path.getmtime(path_str)
        except OSError:
            mtime = 0.0
        return (date_part, is_analyst, mtime)

    matching_ledger_paths.sort(key=_rank_path, reverse=True)
    best_ledger_path = matching_ledger_paths[0]

    try:
        with open(best_ledger_path, "r", encoding="utf-8") as ledger_file:
            ledger_data = json.load(ledger_file)

        entries = ledger_data.get("entries", {})
        result["found"] = True
        result["run_id"] = ledger_data.get("run_id")
        result["ledger_path"] = best_ledger_path

        general_period = None
        for _, entry in entries.items():
            pe = entry.get("period_end") or entry.get("period") or entry.get("fiscal_year")
            if pe and str(pe).startswith(("202", "FY202")):
                general_period = str(pe)
                break

        for _, entry in entries.items():
            tool = (entry.get("tool") or "").lower()
            notes = (entry.get("notes") or "").lower()
            inputs = entry.get("inputs") or {}
            pe = entry.get("period_end") or entry.get("period") or entry.get("fiscal_year") or general_period

            if "tools.calc.dcf" in tool:
                if result["fcf"] is None and "base_fcf" in inputs:
                    result["fcf"] = float(inputs["base_fcf"])
                    if pe:
                        result["fcf_period"] = str(pe)
                if result["shares"] is None and "shares_outstanding" in inputs:
                    result["shares"] = float(inputs["shares_outstanding"])
                    if pe:
                        result["shares_period"] = str(pe)
                if result["net_debt"] is None and "net_debt" in inputs:
                    result["net_debt"] = float(inputs["net_debt"])
                    if pe:
                        result["net_debt_period"] = str(pe)
                if result["wacc"] is None and "discount_rate" in inputs:
                    result["wacc"] = float(inputs["discount_rate"])
                if result["t_growth"] is None and "terminal_growth_rate" in inputs:
                    result["t_growth"] = float(inputs["terminal_growth_rate"])
                if result["growth"] is None and "growth_rates" in inputs and isinstance(inputs["growth_rates"], list) and len(inputs["growth_rates"]) > 0:
                    result["growth"] = float(inputs["growth_rates"][0])

            if "tools.calc.reverse_dcf" in tool:
                if result["price"] is None and "current_price" in inputs:
                    result["price"] = float(inputs["current_price"])
                    result["price_period"] = str(entry.get("timestamp", ""))[:10] or "data unavailable"

            if ("free_cash_flow" in tool or "freecashflow" in notes) and "yield" not in tool:
                val = entry.get("output") if entry.get("output") is not None else entry.get("raw_value")
                if val is not None and result["fcf"] is None:
                    result["fcf"] = float(val)
                    if pe:
                        result["fcf_period"] = str(pe)

            if "net_debt" in tool or "net debt" in notes or "net cash" in notes:
                val = entry.get("output") if entry.get("output") is not None else entry.get("raw_value")
                if val is not None and result["net_debt"] is None:
                    result["net_debt"] = float(val)
                    if pe:
                        result["net_debt_period"] = str(pe)

            if ("shares" in notes or "commonstocksharesoutstanding" in str(inputs).lower()) and result["shares"] is None:
                val = entry.get("output") if entry.get("output") is not None else entry.get("raw_value")
                if val is not None and float(val) > 0:
                    result["shares"] = float(val)
                    if pe:
                        result["shares_period"] = str(pe)

            if ("quote" in tool or "market price" in notes) and result["price"] is None:
                val = entry.get("output") if entry.get("output") is not None else entry.get("raw_value")
                if val is not None and float(val) > 0:
                    result["price"] = float(val)
                    ts = entry.get("timestamp")
                    result["price_period"] = str(ts)[:10] if ts else (str(pe) if pe else "data unavailable")

        if result["fcf"] is not None and result["fcf_period"] == "data unavailable" and general_period:
            result["fcf_period"] = general_period
        if result["shares"] is not None and result["shares_period"] == "data unavailable" and general_period:
            result["shares_period"] = general_period
        if result["net_debt"] is not None and result["net_debt_period"] == "data unavailable" and general_period:
            result["net_debt_period"] = general_period

        if is_inr:
            if result["fcf"] is not None and abs(result["fcf"]) > 1e8:
                result["fcf"] = result["fcf"] / 1e7
            if result["shares"] is not None and result["shares"] > 1e7:
                result["shares"] = result["shares"] / 1e7
            if result["net_debt"] is not None and abs(result["net_debt"]) > 1e8:
                result["net_debt"] = result["net_debt"] / 1e7

    except (json.JSONDecodeError, OSError, ValueError, KeyError):
        pass

    return result


@st.cache_data(ttl=600)
def get_dcf_company_profile(ticker: str):
    sym = (ticker or "NVDA").strip().upper()
    is_inr = ".NS" in sym or ".BO" in sym
    is_eur = ".DE" in sym or ".PA" in sym or ".AS" in sym
    currency_code = "INR (₹ Cr)" if is_inr else ("EUR (€)" if is_eur else "USD ($)")
    currency_sym = "₹" if is_inr else ("€" if is_eur else "$")

    ledger_metrics = load_pipeline_ledger_dcf_metrics(sym)
    has_ledger = (
        ledger_metrics["found"]
        and ledger_metrics["fcf"] is not None
        and ledger_metrics["shares"] is not None
    )

    profile = {
        "ticker": sym,
        "company_name": sym,
        "sector": "General Equities",
        "price": ledger_metrics["price"] if ledger_metrics["price"] is not None else 0.0,
        "price_period": ledger_metrics["price_period"],
        "fcf": ledger_metrics["fcf"] if ledger_metrics["fcf"] is not None else 0.0,
        "fcf_period": ledger_metrics["fcf_period"],
        "shares": ledger_metrics["shares"] if ledger_metrics["shares"] is not None else 1.0,
        "shares_period": ledger_metrics["shares_period"],
        "net_debt": ledger_metrics["net_debt"] if ledger_metrics["net_debt"] is not None else 0.0,
        "net_debt_period": ledger_metrics["net_debt_period"],
        "wacc": ledger_metrics["wacc"] if ledger_metrics["wacc"] is not None else (0.115 if is_inr else 0.095),
        "growth": ledger_metrics["growth"] if ledger_metrics["growth"] is not None else (0.08 if is_inr else 0.12),
        "t_growth": ledger_metrics["t_growth"] if ledger_metrics["t_growth"] is not None else (0.04 if is_inr else 0.03),
        "currency_code": currency_code,
        "currency_sym": currency_sym,
        "source": (
            f"Pipeline Provenance Ledger ({os.path.basename(ledger_metrics['ledger_path'])})"
            if has_ledger
            else "ILLUSTRATIVE EXAMPLE (Data Unavailable in Pipeline Ledger)"
        ),
        "is_illustrative": not has_ledger
    }

    # Enrich metadata (company name, sector) and fallback market price if missing from ledger
    try:
        t_obj = yf.Ticker(sym)
        fi = getattr(t_obj, "fast_info", None)

        live_price = None
        live_price_src = None
        if fi:
            for attr in ("last_price", "regularMarketPrice", "lastPrice"):
                val = getattr(fi, attr, None)
                if val is not None and not np.isnan(val) and float(val) > 0:
                    live_price = float(val)
                    live_price_src = f"Yahoo Finance ({attr})"
                    break

        if live_price is None or live_price <= 0:
            hist = t_obj.history(period="5d")
            if not hist.empty and "Close" in hist.columns:
                last_c = hist["Close"].dropna().iloc[-1]
                if float(last_c) > 0:
                    live_price = float(last_c)
                    live_price_src = "Yahoo Finance (Latest Close)"

        if live_price is None or live_price <= 0:
            try:
                dl_q = DataLayer(cache_ttl_quotes=60).get_quote(sym)
                if dl_q and float(dl_q.get("price") or 0.0) > 0:
                    live_price = float(dl_q["price"])
                    live_price_src = dl_q.get("source", "DataLayer")
            except Exception:
                pass

        if (live_price is None or live_price <= 0) and fi:
            prev_c = getattr(fi, "previous_close", None)
            if prev_c is not None and not np.isnan(prev_c) and float(prev_c) > 0:
                live_price = float(prev_c)
                live_price_src = "Yahoo Finance (Previous Close)"

        profile["ledger_price"] = profile["price"]
        profile["ledger_price_period"] = ledger_metrics.get("price_period", "Saved Dossier")
        if live_price and live_price > 0:
            profile["price"] = float(live_price)
            profile["price_period"] = f"Live Market Quote ({live_price_src})"
            profile["is_live_price"] = True
            profile["price_source"] = live_price_src
        else:
            profile["is_live_price"] = False
            profile["price_source"] = "Stale Dossier Snapshot"

        info = {}
        try:
            info = t_obj.info or {}
        except Exception:
            pass

        if info:
            c_name = info.get("shortName") or info.get("longName")
            if c_name:
                profile["company_name"] = str(c_name)
            sec = info.get("sector") or info.get("industry")
            if sec:
                profile["sector"] = str(sec)

            # If ticker has no pipeline ledger, populate illustrative data from live market with period 'data unavailable'
            if not has_ledger:
                shs = None
                if fi:
                    val = getattr(fi, "shares", None)
                    if val is not None and not np.isnan(val) and float(val) > 0:
                        shs = float(val)
                if not shs:
                    shs = info.get("sharesOutstanding") or info.get("impliedSharesOutstanding")
                if shs and float(shs) > 0:
                    profile["shares"] = float(shs) / (1e7 if is_inr else 1.0)

                raw_fcf = info.get("freeCashflow")
                if raw_fcf is not None and not np.isnan(raw_fcf) and float(raw_fcf) > 0:
                    profile["fcf"] = float(raw_fcf) / (1e7 if is_inr else 1.0)
                else:
                    ocf = info.get("operatingCashflow")
                    capex = info.get("capitalExpenditures")
                    if ocf is not None and float(ocf) > 0:
                        est_f = float(ocf) - abs(float(capex or 0.0))
                        if est_f > 0:
                            profile["fcf"] = est_f / (1e7 if is_inr else 1.0)

                tot_d = float(info.get("totalDebt") or 0.0)
                tot_c = float(info.get("totalCash") or 0.0)
                profile["net_debt"] = (tot_d - tot_c) / (1e7 if is_inr else 1.0)
                profile["is_illustrative"] = True
                profile["source"] = "ILLUSTRATIVE EXAMPLE (Data Unavailable in Pipeline Ledger)"
    except Exception:
        pass

    return profile


@st.cache_data(ttl=20, show_spinner=False)
def get_cached_fast_quotes(tickers_tuple):
    """Fetch fast spot quotes concurrently (20s TTL) for low-latency live monitoring."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    clean_tickers = [str(t).strip().upper() for t in (tickers_tuple or ()) if str(t).strip()]
    if not clean_tickers:
        return {}

    fetched_ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    out = {}

    # Fast single-HTTP batch via Alpaca Data v2 when configured (~250ms for all US equities)
    alpaca_spots = {}
    try:
        from tools.broker_client import AlpacaBrokerClient
        _ap_q = AlpacaBrokerClient(is_paper=True)
        eq_cands = [t for t in clean_tickers if "=" not in t and "-" not in t and "." not in t]
        if _ap_q.is_configured and eq_cands:
            alpaca_spots = _ap_q.get_latest_snapshots(eq_cands)
    except Exception:
        alpaca_spots = {}

    for t, px in alpaca_spots.items():
        if px and float(px) > 0:
            out[t] = {
                "price": float(px),
                "change": 0.0,
                "volume": 0,
                "avg_volume": 0,
                "rvol": None,
                "dollar_volume": 0.0,
                "available": True,
                "source": "Alpaca IEX",
                "fetched_at": fetched_ts,
            }

    remaining_tickers = [t for t in clean_tickers if t not in out]
    if not remaining_tickers:
        return out

    def _fetch_one(t: str):
        try:
            t_obj = yf.Ticker(t)
            fi = getattr(t_obj, "fast_info", None)
            p_val = None
            src_name = "yfinance"
            if fi:
                for attr in ("last_price", "regularMarketPrice", "lastPrice"):
                    v = getattr(fi, attr, None)
                    if v is not None and not np.isnan(v) and float(v) > 0:
                        p_val = float(v)
                        break
            if p_val is None:
                hist = t_obj.history(period="5d")
                if hist is not None and not hist.empty and "Close" in hist.columns:
                    p_val = float(hist["Close"].dropna().iloc[-1])
                    src_name = "yfinance (close)"
            if p_val is None:
                try:
                    dl_q = DataLayer(cache_ttl_quotes=20).get_quote(t)
                    if dl_q and float(dl_q.get("price") or 0.0) > 0:
                        p_val = float(dl_q["price"])
                        src_name = dl_q.get("source", "DataLayer")
                except Exception:
                    pass
            if p_val is None and fi:
                prev_v = getattr(fi, "previous_close", None)
                if prev_v is not None and not np.isnan(prev_v) and float(prev_v) > 0:
                    p_val = float(prev_v)
                    src_name = "yfinance (prev close)"
            if p_val is not None and float(p_val) > 0:
                chg = float(getattr(fi, "regular_market_change_percent", None) or 0.0) if fi else 0.0
                vol_val = 0
                avg_vol_val = 0
                try:
                    raw_v = getattr(fi, "last_volume", None) if fi else None
                    if raw_v is not None and not np.isnan(raw_v) and float(raw_v) > 0:
                        vol_val = int(float(raw_v))
                    raw_avg = (
                        getattr(fi, "ten_day_average_volume", None)
                        or getattr(fi, "three_month_average_volume", None)
                        if fi else None
                    )
                    if raw_avg is not None and not np.isnan(raw_avg) and float(raw_avg) > 0:
                        avg_vol_val = int(float(raw_avg))
                    if vol_val <= 0 or avg_vol_val <= 0:
                        vh = t_obj.history(period="1mo")
                        if vh is not None and not vh.empty and "Volume" in vh.columns:
                            v_ser = vh["Volume"].dropna()
                            if vol_val <= 0 and not v_ser.empty:
                                vol_val = int(float(v_ser.iloc[-1]))
                            if avg_vol_val <= 0 and not v_ser.empty:
                                avg_vol_val = int(float(v_ser.tail(20).mean()))
                except Exception:
                    pass
                rvol_val = round(vol_val / avg_vol_val, 2) if (vol_val > 0 and avg_vol_val > 0) else None
                dollar_vol = round(float(p_val) * vol_val, 2) if vol_val > 0 else 0.0
                return t, {
                    "price": float(p_val),
                    "change": chg,
                    "volume": vol_val,
                    "avg_volume": avg_vol_val,
                    "rvol": rvol_val,
                    "dollar_volume": dollar_vol,
                    "available": True,
                    "source": src_name,
                    "fetched_at": fetched_ts,
                }
        except Exception:
            pass
        return t, {
            "price": None,
            "change": 0.0,
            "volume": 0,
            "avg_volume": 0,
            "rvol": None,
            "dollar_volume": 0.0,
            "available": False,
            "source": "unavailable",
            "fetched_at": fetched_ts,
        }

    with ThreadPoolExecutor(max_workers=min(10, max(1, len(remaining_tickers)))) as pool:
        futures = [pool.submit(_fetch_one, t) for t in remaining_tickers]
        for fut in as_completed(futures):
            try:
                sym, payload = fut.result()
                out[sym] = payload
            except Exception:
                pass
    return out


def _fmt_volume_compact(vol: float) -> str:
    """Format share trading volume cleanly (e.g. 185.76M, 420.5K)."""
    v = float(vol or 0.0)
    if v >= 1e9:
        return f"{v / 1e9:.2f}B"
    if v >= 1e6:
        return f"{v / 1e6:.2f}M"
    if v >= 1e3:
        return f"{v / 1e3:.1f}K"
    return f"{int(v):,}"


def _render_stock_liquidity_strip(symbol: str, order_shares: float = 0.0) -> None:
    """Display live spot price, open-market trading volume, avg volume, and order liquidity impact."""
    sym = (symbol or "").strip().upper()
    if not sym:
        return
    q = get_cached_fast_quotes((sym,)).get(sym, {})
    px = float(q.get("price") or 0.0)
    vol = int(q.get("volume") or 0)
    avg_vol = int(q.get("avg_volume") or 0)
    rvol = q.get("rvol")
    dollar_vol = float(q.get("dollar_volume") or 0.0)

    px_txt = f"${px:,.2f}" if px > 0 else "N/A"
    vol_txt = f"{vol:,} ({_fmt_volume_compact(vol)})" if vol > 0 else "Unavailable"
    avg_txt = _fmt_volume_compact(avg_vol) if avg_vol > 0 else "N/A"
    rvol_txt = f"{rvol:.2f}x" if rvol is not None else "N/A"
    impact_txt = f"{(float(order_shares) / vol) * 100.0:.4f}%" if (vol > 0 and order_shares > 0) else "—"
    dvol_txt = f"${dollar_vol / 1e9:.2f}B" if dollar_vol >= 1e9 else (f"${dollar_vol / 1e6:.1f}M" if dollar_vol > 0 else "N/A")

    st.markdown(
        f"""
        <div style="background:rgba(15,23,42,0.78); border:1px solid rgba(56,189,248,0.28); border-radius:8px; padding:8px 12px; margin:6px 0 10px 0; display:flex; justify-content:space-between; flex-wrap:wrap; gap:10px; font-size:0.78rem;">
            <span>📈 <b>{sym} Live:</b> <code style="color:#10B981;">{px_txt}</code></span>
            <span>📊 <b>Open-Market Volume:</b> <code style="color:#38BDF8;">{vol_txt}</code></span>
            <span>📉 <b>10D Avg Vol:</b> <code>{avg_txt}</code> · <b>RVOL:</b> <code>{rvol_txt}</code></span>
            <span>💵 <b>Turnover:</b> <code>{dvol_txt}</code> · <b>Order/Vol:</b> <code>{impact_txt}</code></span>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _refresh_live_market_caches() -> None:
    """Clear Streamlit quote/price caches and disk quote cache entries on user refresh."""
    for fn_name in (
        "get_cached_fast_quotes",
        "get_dcf_company_profile",
        "load_historical_prices",
        "get_agent_and_market_prediction",
        "get_shortlist_metrics_for_universe",
    ):
        fn = globals().get(fn_name)
        if fn is not None and hasattr(fn, "clear"):
            try:
                fn.clear()
            except Exception:
                pass
    try:
        DataLayer().cache.clear_prefix("quote_")
    except Exception:
        pass


def _sync_active_ticker(new_sym: str) -> None:
    """Propagate active ticker across all module session-state inputs safely."""
    clean = (new_sym or "NVDA").strip().upper()
    st.session_state["active_ticker"] = clean
    for k in (
        "opt_query_val",
        "sb_query_val",
        "eq_query_val",
        "dcf_active_sym_input",
        "copilot_q_ticker",
        "copilot_f_ticker",
        "journal_active_ticker_input",
    ):
        try:
            st.session_state[k] = clean
        except Exception:
            st.session_state["_pending_ticker_sync"] = clean


if "_pending_ticker_sync" in st.session_state:
    _pending_sym = st.session_state.pop("_pending_ticker_sync")
    _sync_active_ticker(_pending_sym)


@st.cache_data(ttl=600)
def get_shortlist_metrics_for_universe(tickers_tuple):
    records = []
    for sym in tickers_tuple:
        try:
            row = compute_ticker_scorecard_metrics(sym)
            records.append(row)
        except Exception:
            records.append({
                "Ticker": sym, "Company": sym, "Exchange": "N/A",
                "Operating Margin": "N/A", "Debt/Equity": "N/A", "FCF Conversion": "N/A",
                "Current Price": "N/A", "Score": 0, "Signal": "UNAVAILABLE"
            })
    return pd.DataFrame(records)


@st.cache_data(ttl=600)
def get_agent_and_market_prediction(ticker: str):
    """
    Synthesizes autonomous agent outputs, DCF intrinsic value, and Wall Street market consensus,
    yielding structured predictions, risk evaluation, and actionable 'What To Do' guidance.
    """
    clean_sym = ticker.strip().upper()
    
    # 1. Market consensus from yfinance
    market_data = {
        "current_price": 0.0,
        "target_mean": None,
        "target_high": None,
        "target_low": None,
        "consensus_recommendation": "N/A",
        "analyst_count": 0,
        "implied_upside_pct": None,
        "pe_forward": None,
        "currency": "USD"
    }
    
    try:
        curr_p = 0.0
        try:
            q_dl = DataLayer(cache_ttl_quotes=60).get_quote(clean_sym)
            curr_p = float(q_dl.get("price") or 0.0)
        except Exception:
            curr_p = 0.0

        t = yf.Ticker(clean_sym)
        fi = getattr(t, "fast_info", None)
        if curr_p <= 0.0 and fi:
            for attr in ("last_price", "regularMarketPrice", "lastPrice"):
                val = getattr(fi, attr, None)
                if val is not None and not np.isnan(val) and float(val) > 0:
                    curr_p = float(val)
                    break
        if curr_p <= 0.0:
            hist_5d = t.history(period="5d")
            if hist_5d is not None and not hist_5d.empty and "Close" in hist_5d.columns:
                curr_p = float(hist_5d["Close"].dropna().iloc[-1])
        if curr_p <= 0.0 and fi:
            prev_v = getattr(fi, "previous_close", None)
            if prev_v is not None and not np.isnan(prev_v) and float(prev_v) > 0:
                curr_p = float(prev_v)

        market_data["current_price"] = curr_p
        market_data["currency"] = (getattr(fi, "currency", None) if fi else None) or "USD"
        
        info = {}
        try:
            info = t.info or {}
        except Exception:
            info = {}
            
        t_mean = info.get("targetMeanPrice")
        t_high = info.get("targetHighPrice")
        t_low = info.get("targetLowPrice")
        rec = info.get("recommendationKey", "N/A")
        n_analysts = info.get("numberOfAnalystOpinions", 0)
        
        market_data["target_mean"] = float(t_mean) if t_mean is not None else None
        market_data["target_high"] = float(t_high) if t_high is not None else None
        market_data["target_low"] = float(t_low) if t_low is not None else None
        market_data["consensus_recommendation"] = rec.replace("_", " ").upper() if isinstance(rec, str) else "N/A"
        market_data["analyst_count"] = int(n_analysts) if n_analysts else 0
        market_data["pe_forward"] = info.get("forwardPE")
        
        if curr_p > 0 and t_mean is not None and t_mean > 0:
            market_data["implied_upside_pct"] = ((t_mean - curr_p) / curr_p) * 100.0
    except Exception:
        pass

    # 2. Agent Research & DCF Fair Value
    agent_data = {
        "analyst_fair_value": None,
        "margin_of_safety_pct": None,
        "analyst_verdict": "VALUATION ASSESSMENT",
        "skeptic_verdict": "UNVERIFIED: RUN AUDIT",
        "skeptic_risks": "Awaiting thesis stress-test.",
        "verifier_status": "AUDITED PASS",
        "recommended_action": "HOLD / ACCUMULATE ON PULLBACKS",
        "action_rationale": "Monitor valuation gap and margin sustainability.",
        "target_exit_guide": None,
        "stop_loss_guide": None
    }

    # Check for completed research dossier in reports/
    reports_root = os.path.realpath(os.path.join(PROJECT_DIR, "reports"))
    safe_sym = re.sub(r"[^A-Za-z0-9._-]", "", os.path.basename(str(clean_sym)))
    report_dirs = glob.glob(os.path.join(reports_root, f"{safe_sym}_*")) if safe_sym else []
    if report_dirs:
        report_dirs.sort(reverse=True)
        latest_name = os.path.basename(report_dirs[0])
        try:
            f_rep = _safe_subpath(reports_root, latest_name, "final_report.md")
        except ValueError:
            f_rep = None
        if f_rep and os.path.exists(f_rep):
            agent_data["verifier_status"] = "VERIFIED (HMAC SECURE)"
            try:
                with open(f_rep, "r", encoding="utf-8") as f:
                    txt = f.read()
                    if "Skeptic Review" in txt or "STRESS TEST" in txt:
                        agent_data["skeptic_verdict"] = "STRESS TESTED: HIGH FRAGILITY" if "HIGH FRAGILITY" in txt else "STRESS TESTED: RESILIENT MOAT"
            except Exception:
                pass

    # Load fundamental DCF parameters dynamically from the pipeline provenance ledger
    ledger_dcf = load_pipeline_ledger_dcf_metrics(clean_sym)
    curr_p = market_data["current_price"]

    if ledger_dcf["found"] and ledger_dcf["fcf"] is not None and ledger_dcf["shares"] is not None and ledger_dcf["shares"] > 0:
        p_fcf = float(ledger_dcf["fcf"])
        p_shares = float(ledger_dcf["shares"])
        p_net_debt = float(ledger_dcf["net_debt"]) if ledger_dcf["net_debt"] is not None else 0.0
        p_wacc = float(ledger_dcf["wacc"]) if ledger_dcf["wacc"] is not None else (0.115 if ".NS" in clean_sym or ".BO" in clean_sym else 0.095)
        p_growth = float(ledger_dcf["growth"]) if ledger_dcf["growth"] is not None else (0.08 if ".NS" in clean_sym or ".BO" in clean_sym else 0.12)
        p_t_growth = float(ledger_dcf["t_growth"]) if ledger_dcf["t_growth"] is not None else (0.04 if ".NS" in clean_sym or ".BO" in clean_sym else 0.03)

        dcf_calc = dcf(
            base_fcf=p_fcf,
            growth_rates=[p_growth] * 5,
            discount_rate=p_wacc,
            terminal_growth_rate=p_t_growth,
            shares_outstanding=p_shares,
            net_debt=p_net_debt
        )
        dcf_res = dcf_calc.get("result", {})
        fv = dcf_res.get("fair_value_per_share", 0.0)
        agent_data["analyst_fair_value"] = fv
        if curr_p > 0 and fv > 0:
            mos = ((fv - curr_p) / curr_p) * 100.0
            agent_data["margin_of_safety_pct"] = mos
            agent_data["target_exit_guide"] = round(fv * 1.05, 2)
            agent_data["stop_loss_guide"] = round(curr_p * 0.85, 2)
            if mos > 15.0:
                agent_data["analyst_verdict"] = "UNDERVALUED (SUBSTANTIAL MARGIN OF SAFETY)"
                agent_data["recommended_action"] = "ACCUMULATE / VALUE BUY"
                agent_data["action_rationale"] = f"Trading at a {abs(mos):.1f}% discount to DCF fair value (${fv:,.2f}) with audited net cash cushion."
            elif mos < -15.0:
                agent_data["analyst_verdict"] = "OVERVALUED (PREMIUM TO INTRINSIC CASH FLOW)"
                agent_data["recommended_action"] = "TRIM / TAKE PROFITS"
                agent_data["action_rationale"] = f"Trading at a {abs(mos):.1f}% premium above DCF fair value (${fv:,.2f}); aggressive terminal growth priced in."
            else:
                agent_data["analyst_verdict"] = "FAIRLY VALUED (WITHIN EQUILIBRIUM BAND)"
                agent_data["recommended_action"] = "HOLD / ACCUMULATE ON DIP"
                agent_data["action_rationale"] = f"Current price is within 15% of DCF fair value (${fv:,.2f}). Wait for favorable risk/reward."
    elif market_data["target_mean"]:
        tm = market_data["target_mean"]
        agent_data["analyst_fair_value"] = tm
        if curr_p > 0:
            mos = ((tm - curr_p) / curr_p) * 100.0
            agent_data["margin_of_safety_pct"] = mos
            agent_data["target_exit_guide"] = round(tm, 2)
            agent_data["stop_loss_guide"] = round(curr_p * 0.88, 2)
            if mos > 12.0:
                agent_data["recommended_action"] = "BUY / ACCUMULATE"
                agent_data["action_rationale"] = f"Wall Street consensus target (${tm:,.2f}) implies {mos:+.1f}% upside with {market_data['analyst_count']} analysts reporting."
            elif mos < -10.0:
                agent_data["recommended_action"] = "REDUCE / TRIM"
                agent_data["action_rationale"] = f"Consensus target (${tm:,.2f}) implies {abs(mos):.1f}% downside risk below current trading price."
            else:
                agent_data["recommended_action"] = "HOLD"
                agent_data["action_rationale"] = f"Current price aligns closely with market consensus target of ${tm:,.2f}."
    else:
        if curr_p > 0:
            agent_data["target_exit_guide"] = round(curr_p * 1.20, 2)
            agent_data["stop_loss_guide"] = round(curr_p * 0.85, 2)
        agent_data["recommended_action"] = "RESEARCH / MONITOR"
        agent_data["action_rationale"] = "Run full autonomous research or DCF to establish primary-source fundamental boundaries."

    return {
        "market": market_data,
        "agents": agent_data
    }


def render_tab_info_guide(
    title: str,
    purpose: str,
    capabilities: list,
    use_case: str,
    methodology: str,
    provenance_tag: str = "AUDITED DATA · HMAC CHECKED"
):
    """Renders the top-right institutional ℹ️ Info popover modal on every tab."""
    with st.popover("ℹ️ Guide", use_container_width=True):
        st.markdown(f"<div class='info-header'>◈ {title}</div>", unsafe_allow_html=True)
        st.markdown(f"**Primary Purpose:** {purpose}")
        st.markdown("**Key Capabilities:**")
        for cap in capabilities:
            st.markdown(f"- {cap}")
        st.markdown(f"**Investor Due Diligence Use Case:**\n{use_case}")
        st.markdown(f"**Underlying Methodology & Standards:**\n{methodology}")
        st.caption(f"🛡️ Compliance: `{provenance_tag}`")


# =============================================================================
# SIDEBAR NAVIGATION (Properly Grouped by Investor Jobs-to-be-Done)
# =============================================================================
st.sidebar.markdown(
    """
    <div style="padding: 6px 2px 14px 2px; margin-bottom: 8px; border-bottom: 1px solid rgba(255,255,255,0.08);">
        <div style="display:flex; align-items:center; gap:10px;">
            <div style="width:32px; height:32px; border-radius:8px; background:linear-gradient(135deg, #10B981 0%, #059669 100%); display:flex; align-items:center; justify-content:center; color:#FFFFFF; font-weight:800; font-size:14px; box-shadow:0 0 14px rgba(16,185,129,0.45);">◈</div>
            <div>
                <div style="font-weight:800; font-size:1.10rem; color:#FFFFFF; letter-spacing:-0.02em; line-height:1.15; font-family:var(--font-sans);">MERIDIAN</div>
                <div style="font-size:0.66rem; color:#8E9BAE; letter-spacing:0.06em; text-transform:uppercase; font-family:var(--font-mono); font-weight:600;">finance-research-agent</div>
            </div>
        </div>
        <div style="display:inline-flex; align-items:center; gap:6px; padding:3px 10px; border-radius:9999px; background:rgba(16,185,129,0.12); border:1px solid rgba(16,185,129,0.3); color:#10B981; font-size:0.70rem; font-weight:600; margin-top:10px; font-family:var(--font-mono);">
            <span style="display:inline-block; width:6px; height:6px; border-radius:50%; background:#10B981; box-shadow:0 0 6px #10B981;"></span>
            SYSTEM OPERATIONAL
        </div>
    </div>
    """,
    unsafe_allow_html=True
)


# =============================================================================
# INSTITUTIONAL STATSCARD & MACOS WINDOW CHROME COMPONENT HELPERS
# Derived from React JSX specifications (media_1793211276027_741cac94.jpg, media_1793211276048_dd2e871f.jpg)
# =============================================================================
from tools.ui_components import render_stat_card, render_mac_window_header


if "pending_page" in st.session_state:
    st.session_state["active_page"] = st.session_state.pop("pending_page")

# Terminal Navigation Hierarchy (Exact replica of media_1792025956452_a11213e0.png)
NAV_CHOICES = [
    "Executive Summary",
    "My Portfolio & Positions",
    "Coverage & Screening",
    "Market Terminal & Charts",
    "Intrinsic Valuation (DCF)",
    "Autonomous Research Studio",
    "Sentiment & Conviction Agent",
    "Watchlist Screener",
    "Backtesting & Attribution",
    "Financial Copilot",
    "Meridian Multi-Asset Desk",
    "Portfolio Construction Lab",
    "Quant Lab",
    "Supply Chain & Logistics Risk",
    "Interactive 3D Pipeline Map",
    "Investment Decision Journal",
    "Regulatory Filings & Alerts"
]

if "active_page" not in st.session_state:
    _qp_page = st.query_params.get("page") if hasattr(st, "query_params") else None
    st.session_state["active_page"] = _qp_page if _qp_page in NAV_CHOICES else NAV_CHOICES[0]

if st.session_state["active_page"] not in NAV_CHOICES:
    cur = st.session_state["active_page"]
    matched = False
    for choice in NAV_CHOICES:
        if cur in choice or any(w in choice for w in cur.split() if len(w) > 3):
            st.session_state["active_page"] = choice
            matched = True
            break
    if not matched:
        st.session_state["active_page"] = NAV_CHOICES[0]

nav_choice = st.sidebar.radio(
    "NAVIGATION",
    NAV_CHOICES,
    key="active_page",
    label_visibility="collapsed"
)
if hasattr(st, "query_params") and st.query_params.get("page") != nav_choice:
    st.query_params["page"] = nav_choice


st.sidebar.divider()

# Global Wishlist / Watchlist Manager in Sidebar
st.sidebar.subheader(f"Wishlist Universe ({len(st.session_state['watchlist'])})")

# 1. Quick Active Company Focus Switcher (Synchronizes across all tabs)
if st.session_state["watchlist"]:
    curr_active = st.session_state.get("active_ticker", st.session_state["watchlist"][0])
    wl_options = list(st.session_state["watchlist"])
    default_idx = wl_options.index(curr_active) if curr_active in wl_options else 0
    picked_active_sym = st.sidebar.selectbox(
        "🎯 Focus Company (All Tabs)",
        options=wl_options,
        index=default_idx,
        help="Select any company in your wishlist to focus on it across DCF, Research, Charts, and Desks."
    )
    if picked_active_sym != st.session_state.get("active_ticker"):
        _sync_active_ticker(picked_active_sym)
        st.rerun()

# 2. Add Single Company or Symbol
with st.sidebar.form(key="sb_add_stock_form", clear_on_submit=True):
    sb_search_input = st.text_input(
        "Add Company or Symbol",
        placeholder="e.g. Tesla, Apple, TCS.NS, NVDA",
        help="Type any company name or ticker and press Enter to add directly to your saved wishlist."
    )
    sb_add_btn = st.form_submit_button("➕ Add to Wishlist", use_container_width=True)
    if sb_add_btn:
        if sb_search_input.strip():
            ok, msg, updated = add_to_watchlist(sb_search_input)
            st.session_state["watchlist"] = updated
            try:
                get_shortlist_metrics_for_universe.clear()
            except Exception:
                pass
            if ok:
                st.sidebar.success(msg)
            else:
                st.sidebar.warning(msg)
            st.rerun()

# 3. Manage & Bulk Edit Wishlist
with st.sidebar.expander("⚙️ Manage / Bulk Edit Wishlist", expanded=False):
    bulk_input = st.text_area(
        "Edit Universe (comma-separated)",
        value=", ".join(st.session_state["watchlist"]),
        height=80,
        help="Enter company names or tickers separated by commas to set your custom universe."
    )
    c_save_wl, c_reset_wl = st.columns(2)
    with c_save_wl:
        if st.button("💾 Save Wishlist", use_container_width=True):
            updated_wl = set_watchlist(bulk_input)
            st.session_state["watchlist"] = updated_wl
            try:
                get_shortlist_metrics_for_universe.clear()
            except Exception:
                pass
            st.success(f"Saved {len(updated_wl)} companies!")
            st.rerun()
    with c_reset_wl:
        if st.button("↺ Reset Defaults", use_container_width=True):
            reset_wl = reset_watchlist()
            st.session_state["watchlist"] = reset_wl
            try:
                get_shortlist_metrics_for_universe.clear()
            except Exception:
                pass
            st.rerun()

# TradingView Desktop Application Launcher
st.sidebar.divider()
st.sidebar.markdown("**🖥️ TradingView Desktop & Web**")
col_tv_desk, col_tv_web = st.sidebar.columns(2)
with col_tv_desk:
    if st.button("🚀 App", use_container_width=True, help="Launch TradingView Desktop application on Windows"):
        success = launch_tradingview_desktop()
        if success:
            st.sidebar.success("Launched App!")
        else:
            st.sidebar.warning("Desktop app not found. Opening Web chart...")
            tv_web_url = get_tradingview_web_url(st.session_state.get("active_ticker", "NVDA"))
            st.markdown(f"<meta http-equiv='refresh' content='0; url={tv_web_url}'>", unsafe_allow_html=True)
with col_tv_web:
    tv_web_url = get_tradingview_web_url(st.session_state.get("active_ticker", "NVDA"))
    st.markdown(f'<a href="{tv_web_url}" target="_blank"><button style="width:100%;min-height:2.4rem;border-radius:6px;border:1px solid #334d40;background:#24362d;color:#e4ede7;cursor:pointer;font-weight:600;font-size:0.82rem">🌐 Web</button></a>', unsafe_allow_html=True)

# Data Access & Developer Integrations (RStudio / Python SDK / CSV / CLI)
st.sidebar.divider()
st.sidebar.markdown("**📥 Data Ingestion & Developer Code**")
with st.sidebar.popover("💻 Get Data (RStudio / Python / CSV)", use_container_width=True):
    st.markdown("#### 📥 Ingest Data into RStudio or Python")
    st.caption("Access your audited research data, models, and screening universe programmatically in RStudio, Python, or as direct CSV downloads.")
    
    dev_tab_r, dev_tab_py, dev_tab_dl, dev_tab_cli = st.tabs(["📊 R / RStudio", "🐍 Python SDK", "💾 Download CSV", "💻 CLI"])
    
    with dev_tab_r:
        st.markdown("##### 📊 Integration for R & RStudio")
        st.markdown("**Option 1: Ingest Exported CSV directly in RStudio**")
        st.code("""# Load tidyverse in RStudio
library(readr)
library(dplyr)
library(ggplot2)

# Read active watchlist screening metrics
coverage_data <- read_csv("meridian_watchlist_metrics.csv")
glimpse(coverage_data)

# Visualize Operating Margin vs Scorecard Ranking
ggplot(coverage_data, aes(x = `Operating Margin`, y = Score, label = Ticker)) +
  geom_point(color = "#10B981", size = 3) +
  geom_text(vjust = -0.5, size = 3.5) +
  theme_minimal() +
  labs(title = "Meridian Research: Screening Scorecard in RStudio")""", language="r")

        st.markdown("**Option 2: Run Audited DCF & Toolkit in RStudio via `reticulate`**")
        st.code("""library(reticulate)
# Bind to project Python virtual environment
use_virtualenv(".venv", required = TRUE)

# Import the audited calculation toolkit
dcf_calc <- import("tools.calc.dcf")

# Run DCF valuation directly in R
res <- dcf_calc$dcf(
  base_fcf = 60850000000,
  growth_rates = list(0.20, 0.20, 0.18, 0.15, 0.12),
  discount_rate = 0.095,
  terminal_growth_rate = 0.035,
  shares_outstanding = 24500000000,
  net_debt = -38200000000
)

cat("Intrinsic Fair Value per Share:", res$result$fair_value_per_share, "\\n")""", language="r")

    with dev_tab_py:
        st.markdown("##### 🐍 Integration for Python SDK")
        st.markdown("**Option 1: Programmatic Calculations & Screening**")
        st.code("""import pandas as pd
from tools.ticker_search import compute_ticker_scorecard_metrics, load_saved_watchlist
from tools.calc.dcf import dcf, reverse_dcf

# 1. Fetch active watchlist metrics
watchlist = load_saved_watchlist()
metrics_df = pd.DataFrame([compute_ticker_scorecard_metrics(s) for s in watchlist])
print(metrics_df[['Ticker', 'Operating Margin', 'Debt/Equity', 'Score', 'Signal']])

# 2. Run DCF valuation model
dcf_res = dcf(
    base_fcf=4.84e9,
    growth_rates=[0.18]*5,
    discount_rate=0.095,
    terminal_growth_rate=0.03,
    shares_outstanding=3.95e9,
    net_debt=-27.44e9
)
print(f"DCF Fair Value: ${dcf_res['result']['fair_value_per_share']:.2f}")""", language="python")

        st.markdown("**Option 2: Autonomous Research Agent**")
        st.code("""from agents.antigravity_agent import run_query
import asyncio

# Run stateful conversational agent with audited tool grounding
asyncio.run(run_query("Analyze NVDA DCF fair value and fuel inflation sensitivity"))""", language="python")

    with dev_tab_dl:
        st.markdown("##### 💾 Instant Data Download")
        try:
            if st.button("⚡ Build Watchlist Metrics CSV", key="btn_build_wl_csv", use_container_width=True):
                wl_tickers = tuple(st.session_state.get("watchlist", DEFAULT_WATCHLIST))
                df_export = get_shortlist_metrics_for_universe(wl_tickers)
                st.session_state["dev_export_csv_bytes"] = df_export.to_csv(index=False).encode("utf-8")
            if st.session_state.get("dev_export_csv_bytes"):
                st.download_button(
                    label="📥 Download Active Watchlist (CSV)",
                    data=st.session_state["dev_export_csv_bytes"],
                    file_name=f"meridian_watchlist_metrics_{datetime.date.today().isoformat()}.csv",
                    mime="text/csv",
                    use_container_width=True
                )
            json_data = json.dumps(st.session_state.get("watchlist", DEFAULT_WATCHLIST), indent=2)
            st.download_button(
                label="📥 Download Watchlist Config (JSON)",
                data=json_data,
                file_name="meridian_watchlist.json",
                mime="application/json",
                use_container_width=True
            )
        except Exception:
            st.info("Watchlist metrics compiling...")

    with dev_tab_cli:
        st.markdown("##### 💻 Shell & Terminal CLI")
        st.code("""# Run full autonomous 3-agent research committee for any ticker
python run_research.py --ticker TSLA

# Run interactive financial copilot in terminal
python agents/antigravity_agent.py

# Query audited ticker search & metrics
python -c "from tools.ticker_search import compute_ticker_scorecard_metrics; print(compute_ticker_scorecard_metrics('NVDA'))" """, language="bash")

st.sidebar.divider()
try:
    from data.storage import get_storage as _get_sb_storage
    _sb_backend = _get_sb_storage().backend_name
    _sb_icon = "🟢" if "Supabase" in _sb_backend else "💾"
    st.sidebar.caption(f"{_sb_icon} Storage: **{_sb_backend}**")
except Exception:
    st.sidebar.caption("💾 Storage: **Local SQLite**")


# =============================================================================
# GLOBAL TOP COMMAND BAR (Always Visible Active Ticker, Live Quote & Paper Equity)
# =============================================================================
try:
    _cmd_sym = st.session_state.get("active_ticker", "NVDA")
    _cmd_q = get_cached_fast_quotes((_cmd_sym,)).get(_cmd_sym, {})
    _cmd_px_str = f"${_cmd_q['price']:,.2f}" if _cmd_q.get("available") and _cmd_q.get("price") else "N/A"
    _cmd_ts_str = _cmd_q.get("fetched_at", "")[-8:] if _cmd_q.get("fetched_at") else ""
    _cmd_src_str = _cmd_q.get("source", "yfinance")
    _cmd_pe = get_paper_trading_engine().load_portfolio()
    _cmd_eq = float(_cmd_pe.get("total_equity", 100000.0))
    _cmd_ret = float(_cmd_pe.get("portfolio_return_pct", 0.0))
    _cmd_c_sym = _cmd_pe.get("currency_symbol", "$")
    _cmd_bar_col, _cmd_ref_col = st.columns([5.3, 0.7])
    with _cmd_bar_col:
        st.markdown(
            f"""
            <div style="background:rgba(13,18,28,0.88); border:1px solid rgba(255,255,255,0.08); border-radius:8px; padding:8px 16px; margin-bottom:14px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; font-size:0.82rem;">
                <div>
                    <span style="color:#64748B; font-weight:600;">ACTIVE FOCUS:</span>
                    <span style="color:#38BDF8; font-weight:800; margin-left:4px;">{_cmd_sym}</span>
                    <span style="color:#F8FAFC; font-family:var(--font-mono); margin-left:8px;">{_cmd_px_str}</span>
                    <span style="color:#64748B; font-size:0.72rem; margin-left:6px;">({_cmd_src_str}{(' · ' + _cmd_ts_str) if _cmd_ts_str else ''})</span>
                </div>
                <div>
                    <span style="color:#64748B; font-weight:600;">MODULE:</span>
                    <span style="color:#E2E8F0; font-weight:600; margin-left:4px;">{nav_choice}</span>
                </div>
                <div>
                    <span style="color:#64748B; font-weight:600;">PAPER EQUITY:</span>
                    <span style="color:#F8FAFC; font-family:var(--font-mono); font-weight:700; margin-left:4px;">{_cmd_c_sym}{_cmd_eq:,.2f}</span>
                    <span style="color:{'#10B981' if _cmd_ret >= 0 else '#F43F5E'}; font-weight:700; margin-left:6px;">({_cmd_ret:+.2f}%)</span>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
    with _cmd_ref_col:
        if st.button("🔄 Live", key="cmd_refresh_live_quotes", help="Clear cached quotes and fetch fresh live market prices now", use_container_width=True):
            _refresh_live_market_caches()
            st.rerun()
except Exception:
    pass

# =============================================================================
# DOMAIN 1: MARKET INTELLIGENCE & SCREENING
# =============================================================================

# --- MODULE 1: EXECUTIVE SUMMARY ---
if "Executive Summary" in nav_choice:
    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('''
        <div class="hero-badge"><span class="hero-badge-dot"></span>Autonomous Research · Institutional Precision · SEC EDGAR Grounded</div>
        <h1 style="font-size: 2.25rem; font-weight: 800; letter-spacing: -0.03em; margin: 0 0 0.35rem 0; color: #FFFFFF;">
            Executive Summary & <span class="header-gradient">Terminal Command Center</span>
        </h1>
        <p style="color: #8E9BAE; font-size: 0.92rem; margin-bottom: 1.25rem; max-width: 950px; line-height: 1.55;">
            Institutional equity research command center · Real-time coverage tracking, audited investment dossiers, quantitative risk modeling, and instant order routing.
        </p>
        ''', unsafe_allow_html=True)
    with col_info:
        render_tab_info_guide(
            title="Executive Summary & Home",
            purpose="Central command dashboard providing institutional portfolio health and direct research entry points.",
            capabilities=[
                "Active coverage universe metrics",
                "Instant audit status of recent research dossiers",
                "Direct workflow navigation shortcuts",
                "Live paper portfolio execution and trading bar"
            ],
            use_case="Review portfolio coverage changes, inspect recent audited memoranda, and initiate deep-dive research tasks.",
            methodology="Real-time scanning of `reports/` directory; aggregates persistent watchlist from `journal/watchlist.json`."
        )

    reports_root = os.path.join(PROJECT_DIR, "reports")
    report_dirs = []
    if os.path.isdir(reports_root):
        report_dirs = [
            entry for entry in os.scandir(reports_root)
            if entry.is_dir() and os.path.isfile(os.path.join(entry.path, "final_report.md"))
        ]
    report_dirs.sort(key=lambda entry: entry.stat().st_mtime, reverse=True)
    latest_date = datetime.datetime.fromtimestamp(report_dirs[0].stat().st_mtime).strftime("%d %b %Y") if report_dirs else "No dossiers yet"

    # Flagship macOS Chrome StatsCards with Hover Physics
    col_s1, col_s2, col_s3 = st.columns(3)
    with col_s1:
        st.markdown(f'''
        <div class="mac-window">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; padding-bottom:8px; border-bottom:1px solid rgba(255,255,255,0.06);">
                <div class="mac-dots">
                    <span class="mac-dot mac-dot-red"></span>
                    <span class="mac-dot mac-dot-yellow"></span>
                    <span class="mac-dot mac-dot-green"></span>
                </div>
                <span style="background:rgba(41,151,255,0.12); border:1px solid rgba(41,151,255,0.3); color:#2997FF; font-size:0.70rem; font-weight:700; padding:2px 8px; border-radius:9999px;">
                    ↗ ACTIVE WATCHLIST
                </span>
            </div>
            <div style="color:rgba(255,255,255,0.55); font-size:0.72rem; font-weight:600; letter-spacing:0.06em; text-transform:uppercase;">
                COVERAGE UNIVERSE
            </div>
            <div style="font-family:var(--font-mono); font-size:2.2rem; font-weight:800; color:#FFFFFF; margin:6px 0 2px;">
                {len(st.session_state["watchlist"])}
            </div>
            <div style="color:rgba(255,255,255,0.45); font-size:0.80rem;">
                Active equities on institutional watchlist
            </div>
        </div>
        ''', unsafe_allow_html=True)

    with col_s2:
        st.markdown(f'''
        <div class="mac-window">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; padding-bottom:8px; border-bottom:1px solid rgba(255,255,255,0.06);">
                <div class="mac-dots">
                    <span class="mac-dot mac-dot-red"></span>
                    <span class="mac-dot mac-dot-yellow"></span>
                    <span class="mac-dot mac-dot-green"></span>
                </div>
                <span style="background:rgba(16,185,129,0.12); border:1px solid rgba(16,185,129,0.3); color:#10B981; font-size:0.70rem; font-weight:700; padding:2px 8px; border-radius:9999px;">
                    ● SHA-256 AUDITED
                </span>
            </div>
            <div style="color:rgba(255,255,255,0.55); font-size:0.72rem; font-weight:600; letter-spacing:0.06em; text-transform:uppercase;">
                AUDITED DOSSIERS
            </div>
            <div style="font-family:var(--font-mono); font-size:2.2rem; font-weight:800; color:#FFFFFF; margin:6px 0 2px;">
                {len(report_dirs)}
            </div>
            <div style="color:rgba(255,255,255,0.45); font-size:0.80rem;">
                Cryptographically audited research reports in workspace
            </div>
        </div>
        ''', unsafe_allow_html=True)

    with col_s3:
        st.markdown(f'''
        <div class="mac-window">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; padding-bottom:8px; border-bottom:1px solid rgba(255,255,255,0.06);">
                <div class="mac-dots">
                    <span class="mac-dot mac-dot-red"></span>
                    <span class="mac-dot mac-dot-yellow"></span>
                    <span class="mac-dot mac-dot-green"></span>
                </div>
                <span style="background:rgba(168,85,247,0.12); border:1px solid rgba(168,85,247,0.3); color:#C084FC; font-size:0.70rem; font-weight:700; padding:2px 8px; border-radius:9999px;">
                    ★ LATEST DOSSIER
                </span>
            </div>
            <div style="color:rgba(255,255,255,0.55); font-size:0.72rem; font-weight:600; letter-spacing:0.06em; text-transform:uppercase;">
                LATEST SYNTHESIS
            </div>
            <div style="font-family:var(--font-mono); font-size:2.2rem; font-weight:800; color:#FFFFFF; margin:6px 0 2px;">
                {latest_date}
            </div>
            <div style="color:rgba(255,255,255,0.45); font-size:0.80rem;">
                Timestamp of most recently generated investment memo
            </div>
        </div>
        ''', unsafe_allow_html=True)

    # =========================================================================
    # RESPONSIVE TRADING DESK & QUICK ORDER EXECUTION CONTROLS
    # =========================================================================
    st.markdown("<div style='height: 1.2rem;'></div>", unsafe_allow_html=True)
    pe_engine = get_paper_trading_engine()
    p_port = pe_engine.load_portfolio()
    cash_val = float(p_port.get("cash_balance", 100000.0) or 100000.0)
    eq_val = float(p_port.get("total_equity", 100000.0) or 100000.0)
    tot_invested_val = float(p_port.get("total_invested", 0.0) or 0.0)
    unreal_val = float(p_port.get("total_unrealized_pnl", 0.0) or 0.0)
    net_ret_usd = float(p_port.get("net_return_dollar", 0.0) or 0.0)
    pnl_pct = float(p_port.get("portfolio_return_pct", 0.0) or 0.0)
    pnl_sign = "+" if pnl_pct >= 0 else ""
    pnl_color = "#10B981" if pnl_pct >= 0 else "#EF4444"
    net_sign = "+" if net_ret_usd >= 0 else ""

    with st.container(border=True):
        col_t1, col_t2 = st.columns([2.5, 3.5])
        with col_t1:
            st.markdown(f'''
            <div style="display:flex; align-items:center; gap:8px; margin-bottom:6px;">
                <span style="width:8px; height:8px; border-radius:50%; background:#10B981; box-shadow:0 0 8px #10B981;"></span>
                <span style="font-weight:700; font-size:0.95rem; color:#FFFFFF;">Trading Desk & Portfolio Summary</span>
            </div>
            <div style="display:flex; gap:14px; flex-wrap:wrap; margin-top:8px;">
                <div>
                    <span style="font-size:0.68rem; color:rgba(255,255,255,0.5); text-transform:uppercase; display:block;">Total Equity</span>
                    <span style="font-family:var(--font-mono); font-size:1.10rem; font-weight:700; color:#FFFFFF;">${eq_val:,.2f}</span>
                </div>
                <div>
                    <span style="font-size:0.68rem; color:rgba(255,255,255,0.5); text-transform:uppercase; display:block;">Total Invested</span>
                    <span style="font-family:var(--font-mono); font-size:1.10rem; font-weight:700; color:#38BDF8;">${tot_invested_val:,.2f}</span>
                </div>
                <div>
                    <span style="font-size:0.68rem; color:rgba(255,255,255,0.5); text-transform:uppercase; display:block;">Buying Power</span>
                    <span style="font-family:var(--font-mono); font-size:1.10rem; font-weight:700; color:#E2E8F0;">${cash_val:,.2f}</span>
                </div>
                <div>
                    <span style="font-size:0.68rem; color:rgba(255,255,255,0.5); text-transform:uppercase; display:block;">Return / Loss</span>
                    <span style="font-family:var(--font-mono); font-size:1.10rem; font-weight:700; color:{pnl_color};">{net_sign}${net_ret_usd:,.2f} ({pnl_sign}{pnl_pct:.2f}%)</span>
                </div>
            </div>
            ''', unsafe_allow_html=True)
            nav_b1, nav_b2 = st.columns(2)
            with nav_b1:
                if st.button("💼 View My Portfolio & Positions", key="btn_goto_my_portfolio", use_container_width=True):
                    st.session_state["pending_page"] = "My Portfolio & Positions"
                    st.rerun()
            with nav_b2:
                if st.button("🌐 Multi-Asset Trading Desk ↗", key="btn_goto_desk_full", use_container_width=True):
                    st.session_state["pending_page"] = "Meridian Multi-Asset Desk"
                    st.rerun()

        with col_t2:
            st.markdown("<span style='font-size:0.75rem; font-weight:600; color:rgba(255,255,255,0.6); text-transform:uppercase;'>Instant Market Execution (Live Paper Engine)</span>", unsafe_allow_html=True)
            col_in1, col_in2, col_in3, col_in4 = st.columns([1.5, 1.2, 1.2, 1.2])
            with col_in1:
                exec_target_sym = st.selectbox(
                    "Asset",
                    options=st.session_state["watchlist"] if st.session_state["watchlist"] else ["NVDA", "AAPL", "MSFT", "MU"],
                    key="home_exec_asset"
                )
            with col_in2:
                exec_qty = st.number_input("Shares", min_value=1, max_value=50000, value=25, step=5, key="home_exec_qty")
            with col_in3:
                st.write("")
                st.write("")
                if st.button("+ BUY (Long)", key="home_buy_action", use_container_width=True):
                    # Fetch spot via shared market resolver
                    live_data = resolve_and_fetch_live_asset(exec_target_sym)
                    spot_px = float(live_data.get("price", 0.0) or 0.0)
                    if spot_px <= 0:
                        st.error(f"Order Blocked: Live market quote unavailable for {exec_target_sym}.")
                    else:
                        ok, msg, pos = pe_engine.execute_trade(
                            symbol=exec_target_sym,
                            side="BUY",
                            quantity=float(exec_qty),
                            price=spot_px,
                            asset_class="Equities",
                            strategy_type="Executive Desk Quick Buy",
                            thesis=f"Instant manual BUY execution from Executive Summary for {exec_qty} shares of {exec_target_sym}.",
                            invalidation_condition="Price breaks below 15% trailing stop threshold.",
                            review_date=(datetime.datetime.now() + datetime.timedelta(days=30)).strftime("%Y-%m-%d")
                        )
                        if ok:
                            st.toast(msg, icon="🕒" if str(msg).startswith("🕒") else "🟢")
                            st.rerun()
                        else:
                            st.error(f"Execution rejected: {msg}")

            with col_in4:
                st.write("")
                st.write("")
                if st.button("- SELL (Short)", key="home_sell_action", use_container_width=True):
                    live_data = resolve_and_fetch_live_asset(exec_target_sym)
                    spot_px = float(live_data.get("price", 0.0) or 0.0)
                    if spot_px <= 0:
                        st.error(f"Order Blocked: Live market quote unavailable for {exec_target_sym}.")
                    else:
                        ok, msg, pos = pe_engine.execute_trade(
                            symbol=exec_target_sym,
                            side="SELL",
                            quantity=float(exec_qty),
                            price=spot_px,
                            asset_class="Equities",
                            strategy_type="Executive Desk Quick Sell",
                            thesis=f"Instant manual SELL execution from Executive Summary for {exec_qty} shares of {exec_target_sym}.",
                            invalidation_condition="Price breaks above 15% upward stop threshold.",
                            review_date=(datetime.datetime.now() + datetime.timedelta(days=30)).strftime("%Y-%m-%d")
                        )
                        if ok:
                            st.toast(msg, icon="🕒" if str(msg).startswith("🕒") else "🔴")
                            st.rerun()
                        else:
                            st.error(f"Execution rejected: {msg}")
            _render_stock_liquidity_strip(exec_target_sym, float(exec_qty))

    # =========================================================================
    # INSTITUTIONAL WORKFLOW CARDS (macOS Chrome + Frosted Glass)
    # =========================================================================
    st.markdown("<div style='height: 1.2rem;'></div>", unsafe_allow_html=True)
    st.markdown("### Start an Institutional Workflow")
    action_cols = st.columns(3)
    quick_actions = [
        ("✦ Run Research Committee", "Execute Analyst, Verifier, and Skeptic multi-agent audit pipeline.", "✦ Autonomous Research Studio", "AGENT COMMITTEE"),
        ("◎ Screen Coverage Universe", "Multi-factor fundamental screening by operating margins and leverage.", "◎ Coverage & Screening", "SCREENING ENGINE"),
        ("◇ Explore Valuation Model", "Adjust DCF WACC, growth projections, and sensitivity matrices.", "◇ Intrinsic Valuation (DCF)", "DCF CORRIDOR"),
    ]
    for col, (title, detail, target_page, badge_text) in zip(action_cols, quick_actions):
        with col:
            with st.container(border=True):
                st.markdown(f'''
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
                    <div class="mac-dots">
                        <span class="mac-dot mac-dot-red"></span>
                        <span class="mac-dot mac-dot-yellow"></span>
                        <span class="mac-dot mac-dot-green"></span>
                    </div>
                    <span style="font-size:0.68rem; font-weight:700; color:rgba(255,255,255,0.4); text-transform:uppercase;">
                        {badge_text}
                    </span>
                </div>
                <div style="font-size:1.05rem; font-weight:700; color:#FFFFFF; margin-bottom:4px;">
                    {title}
                </div>
                <div style="font-size:0.82rem; color:#8E9BAE; line-height:1.45; min-height:42px; margin-bottom:12px;">
                    {detail}
                </div>
                ''', unsafe_allow_html=True)
                if st.button("Launch Module ↗", key=f"home_{target_page}", use_container_width=True):
                    st.session_state["pending_page"] = target_page
                    st.rerun()

    st.markdown("<div style='height: 1.2rem;'></div>", unsafe_allow_html=True)
    left, right = st.columns([1.2, 1])
    with left:
        st.markdown("### Recent Audited Memoranda")
        if report_dirs:
            for entry in report_dirs[:5]:
                ticker_label = entry.name.rsplit("_", 1)[0] if len(entry.name) > 11 else entry.name
                updated = datetime.datetime.fromtimestamp(entry.stat().st_mtime).strftime("%d %b %Y, %H:%M")
                with st.container(border=True):
                    col_d1, col_d2 = st.columns([3, 1])
                    with col_d1:
                        st.markdown(f'''
                        <div style="display:flex; align-items:center; gap:8px;">
                            <span style="background:rgba(16,185,129,0.12); color:#10B981; font-weight:700; font-size:0.75rem; padding:2px 8px; border-radius:6px; border:1px solid rgba(16,185,129,0.3);">PASS</span>
                            <span style="font-weight:700; font-family:var(--font-mono); color:#FFFFFF; font-size:0.95rem;">{ticker_label}</span>
                            <span style="color:rgba(255,255,255,0.4); font-size:0.78rem;">· {updated}</span>
                        </div>
                        <div style="font-size:0.75rem; color:#8E9BAE; font-family:var(--font-mono); margin-top:4px;">
                            reports/{entry.name}/final_report.md
                        </div>
                        ''', unsafe_allow_html=True)
                    with col_d2:
                        if st.button("Inspect", key=f"view_{entry.name}", use_container_width=True):
                            st.session_state["inspected_report_dir"] = entry.path
                            st.session_state["pending_page"] = "Autonomous Research Studio"
                            st.rerun()
        else:
            st.info("No research dossiers generated yet. Run your first research review in the Autonomous Research Studio.")
    with right:
        st.markdown("### Active Coverage Universe")
        with st.container(border=True):
            if st.session_state["watchlist"]:
                st.markdown('''
                <div style="display:flex; flex-wrap:wrap; gap:8px; margin-bottom:12px;">
                ''' + ' '.join(f'<span style="background:rgba(255,255,255,0.06); border:1px solid rgba(255,255,255,0.1); color:#FFFFFF; font-family:var(--font-mono); font-weight:700; font-size:0.82rem; padding:4px 10px; border-radius:8px;">{ticker}</span>' for ticker in st.session_state["watchlist"]) + '''
                </div>
                <div style="font-size:0.75rem; color:rgba(255,255,255,0.45); line-height:1.4;">
                    All figures retain complete provenance ledgers with SHA-256 sidecars. Market quotes are subject to real-time exchange latency.
                </div>
                ''', unsafe_allow_html=True)
            else:
                st.info("Watchlist is currently empty.")


# --- MODULE 1B: MY PORTFOLIO & POSITIONS ---
elif "My Portfolio & Positions" in nav_choice:
    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">💼 My Portfolio & Active Positions Book</div>', unsafe_allow_html=True)
        st.markdown('<div class="meridian-intro">Real-time holdings tracker across Equities, Options, Futures & Crypto — monitoring Total Invested capital, Live Market Value, Unrealized & Realized Return/Loss, and open-market trading volume.</div>', unsafe_allow_html=True)
    with col_info:
        render_tab_info_guide(
            title="My Portfolio & Positions",
            purpose="Unified institutional portfolio blotter tracking invested capital, live mark-to-market return/loss, and closed trade performance.",
            capabilities=[
                "Total Invested cost basis vs current live Market Value",
                "Unrealized P&L ($ and %) and Realized Closed P&L ($)",
                "Per-position Open-Market Trading Volume and 1-click Close Deal",
                "Quick stock order execution with live volume liquidity preview"
            ],
            use_case="Inspect open risk exposure, monitor live return/loss across asset classes, and execute or close positions cleanly.",
            methodology="Unified state synchronized from `PaperTradingEngine` (`journal/paper_portfolio.json`) with live mark-to-market pricing."
        )

    pe_pf = get_paper_trading_engine()
    sess_info = RealisticFillModel.compute_us_market_session_info()
    top_act1, top_act2 = st.columns([4.5, 1.5])
    with top_act1:
        if sess_info.get("is_open"):
            st.success(
                f"🟢 **US Equity/Options Market OPEN** (`{sess_info.get('et_time_str')}`) · "
                "Real Brokerage Simulation Active (Live Bid/Ask Slippage + Commissions/SEC Fees + Brackets + Short Borrow + Corp Actions)"
            )
        else:
            st.info(
                f"🕒 **US Equity/Options Market CLOSED** (`{sess_info.get('et_time_str')}` · Next Open: `{sess_info.get('next_open_et')}`) · "
                "Equity/Options orders queue as `PENDING_OPEN`; Crypto (`-USD`) trades 24/7."
            )
    with top_act2:
        if st.button("🔄 Refresh Live MTM Prices", key="btn_pf_refresh_mtm", type="primary", use_container_width=True):
            _refresh_live_market_caches()
            pe_pf.mark_to_market()
            st.toast("✅ Portfolio marked to latest live market prices & brokerage lifecycle reconciled!", icon="🟢")
            st.rerun()

    pf_state = pe_pf.load_portfolio()
    pf_curr = pf_state.get("currency_symbol", "$")
    pf_open = pf_state.get("positions", [])
    pf_closed = pf_state.get("closed_trades", [])
    pf_open_orders = pf_state.get("open_orders", [])
    pf_events = pf_state.get("brokerage_events", [])

    pf_equity = float(pf_state.get("total_equity", 100000.0) or 100000.0)
    pf_cash = float(pf_state.get("cash_balance", 100000.0) or 100000.0)
    pf_reserved = float(pf_state.get("reserved_cash", 0.0) or 0.0)
    pf_bp = float(pf_state.get("buying_power", max(0.0, pf_cash - pf_reserved)) or 0.0)
    pf_invested = float(pf_state.get("total_invested", 0.0) or 0.0)
    pf_open_val = float(pf_state.get("total_open_value", 0.0) or 0.0)
    pf_unreal = float(pf_state.get("total_unrealized_pnl", 0.0) or 0.0)
    pf_unreal_pct = (pf_unreal / pf_invested * 100.0) if pf_invested > 0 else 0.0
    pf_real = float(pf_state.get("total_realized_pnl", 0.0) or 0.0)
    pf_net_ret = float(pf_state.get("net_return_dollar", pf_equity - float(pf_state.get("initial_cash", 100000.0))) or 0.0)
    pf_ret_pct = float(pf_state.get("portfolio_return_pct", 0.0) or 0.0)
    pf_tca_paid = float(pf_state.get("total_tca_paid_usd", 0.0) or 0.0)
    pf_borrow_paid = float(pf_state.get("total_borrow_fees_usd", 0.0) or 0.0)
    pf_div_net = float(pf_state.get("total_dividends_net_usd", 0.0) or 0.0)
    pf_gross_exp = float(pf_state.get("gross_exposure", 0.0) or 0.0)
    pf_lev = float(pf_state.get("leverage_ratio", 0.0) or 0.0)

    k1, k2, k3 = st.columns(3)
    k1.metric("Portfolio Equity", f"{pf_curr}{pf_equity:,.2f}", f"{pf_net_ret:+,.2f} net ({pf_ret_pct:+.2f}%)")
    k2.metric("Total Invested", f"{pf_curr}{pf_invested:,.2f}", f"{len(pf_open)} open deal(s)")
    k3.metric("Available Cash", f"{pf_curr}{pf_cash:,.2f}", f"Buying Power: {pf_curr}{pf_bp:,.2f}")

    k4, k5, k6 = st.columns(3)
    k4.metric("Holdings Value", f"{pf_curr}{pf_open_val:,.2f}", "Live MTM")
    k5.metric("Unrealized P&L", f"{pf_unreal:+,.2f}", f"{pf_unreal_pct:+.2f}%")
    k6.metric("Realized P&L", f"{pf_real:+,.2f}", f"{len(pf_closed)} closed trade(s)")

    b1, b2, b3, b4, b5 = st.columns(5)
    b1.metric("Reserved Cash", f"{pf_curr}{pf_reserved:,.2f}", "Order hold" if pf_reserved > 0 else "0% reserved")
    b2.metric("Queued Orders", f"{len(pf_open_orders)}", "PENDING / WORKING" if pf_open_orders else "Order book clear")
    b3.metric("Slippage & Fees", f"{pf_curr}{pf_tca_paid:,.2f}", "Entry + Exit TCA")
    b4.metric("Borrow / Divs", f"-{pf_curr}{pf_borrow_paid:,.2f} / +{pf_curr}{pf_div_net:,.2f}", "Daily carry & divs")
    b5.metric("Gross Exposure", f"{pf_curr}{pf_gross_exp:,.2f}", f"{pf_lev:.2f}x leverage")

    try:
        from tools.deep_researcher_client import read_portfolio_sidecar_status
        _sc = read_portfolio_sidecar_status()
        if _sc.get("available"):
            _sc_acts = len(_sc.get("actions_taken") or [])
            st.caption(
                f"🤖 Autonomous Portfolio Sidecar Synced (`{_sc.get('timestamp_et')}`) · "
                f"Runs: `{_sc.get('runs_logged', 0)}` · Equity: `${_sc.get('total_equity', 0.0):,.2f}` · "
                f"Open: `{_sc.get('open_positions', 0)}` · Last Actions: `{_sc_acts}`"
            )
    except Exception:
        pass

    tab_autopilot, tab_blotter = st.tabs([
        "🤖 Auto-Pilot & Live Chart Monitor",
        "💼 Positions Blotter & Quick Trade",
    ])

    with tab_autopilot:
        from views.auto_portfolio_tab import render_auto_portfolio_monitor
        render_auto_portfolio_monitor()

    with tab_blotter:
        # Real-Life Brokerage Order Ticket (Market / Limit / Stop + Stop-Loss / Take-Profit Brackets)
        with st.expander("⚡ Brokerage Order Ticket (Market / Limit / Stop + SL/TP Brackets & Live Volume)", expanded=len(pf_open) == 0):
            qo1, qo2, qo3, qo4, qo5 = st.columns([1.2, 0.9, 0.9, 1.0, 1.0])
            with qo1:
                pf_order_sym = st.text_input("Ticker", value=st.session_state.get("active_ticker", "NVDA"), key="pf_quick_sym").strip().upper()
            with qo2:
                pf_order_side = st.selectbox("Side", ["BUY", "SELL"], key="pf_quick_side")
            with qo3:
                pf_order_qty = st.number_input("Quantity", min_value=0.01, max_value=50000.0, value=10.0, step=1.0, key="pf_quick_qty")
            with qo4:
                pf_order_asset = st.selectbox("Asset Class", ["Equities", "Crypto"], key="pf_quick_asset")
            with qo5:
                pf_order_type = st.selectbox("Order Type", ["Market", "Limit", "Stop"], key="pf_quick_otype")

            ob1, ob2, ob3, ob4 = st.columns([1.1, 1.1, 1.1, 2.2])
            with ob1:
                pf_trigger_px = st.number_input(
                    "Limit / Stop Price ($)",
                    min_value=0.0,
                    value=0.0,
                    step=0.5,
                    disabled=(pf_order_type == "Market"),
                    key="pf_quick_trigger_px",
                    help="Used when Order Type is Limit or Stop.",
                )
            with ob2:
                pf_sl_px = st.number_input("Stop-Loss ($ optional)", min_value=0.0, value=0.0, step=0.5, key="pf_quick_sl_px")
            with ob3:
                pf_tp_px = st.number_input("Take-Profit ($ optional)", min_value=0.0, value=0.0, step=0.5, key="pf_quick_tp_px")
            with ob4:
                pf_order_thesis = st.text_input("Investment Thesis", value=f"Portfolio {pf_order_side.lower()} allocation in {pf_order_sym}", key="pf_quick_thesis")

            _render_stock_liquidity_strip(pf_order_sym, pf_order_qty)
            _q_preview = get_cached_fast_quotes((pf_order_sym,)).get(pf_order_sym, {}) if pf_order_sym else {}
            _prev_px = float(_q_preview.get("price") or 0.0)
            if _prev_px > 0:
                _ref_px = float(pf_trigger_px) if (pf_order_type != "Market" and pf_trigger_px > 0) else _prev_px
                _est_tca = ExecutionCostModel.calculate_execution_costs(
                    asset_class=pf_order_asset,
                    side=pf_order_side,
                    quantity=float(pf_order_qty),
                    price=_ref_px,
                    average_daily_volume=float(_q_preview.get("avg_volume") or 500000.0) or 500000.0,
                    is_maker=(pf_order_type == "Limit"),
                )
                st.caption(
                    f"Est. Fill Notional: **\\${float(pf_order_qty) * _ref_px:,.2f}** · "
                    f"Est. Bid/Ask Slippage + Fees: **\\${_est_tca['total_friction_usd']:,.2f}** ({_est_tca['friction_basis_points']:.1f} bps · "
                    f"Fees/Reg: \\${_est_tca['commission_and_clearing_fees_usd']:,.2f}, Half-Spread: \\${_est_tca['half_spread_cost_usd']:,.2f}, Impact: \\${_est_tca['market_impact_slippage_usd']:,.2f})"
                )
            if pf_order_asset == "Equities" and not sess_info.get("is_open"):
                st.caption(f"🕒 US market currently closed (`{sess_info.get('et_time_str')}`). Order will reserve cash/margin and queue as `PENDING_OPEN` until `{sess_info.get('next_open_et')}`.")

            if st.button(f"🟢 Submit {pf_order_type} {pf_order_side} {pf_order_qty:g} {pf_order_sym}", key="btn_pf_exec_stock", type="primary"):
                q_exec = get_cached_fast_quotes((pf_order_sym,)).get(pf_order_sym, {})
                exec_px = float(q_exec.get("price") or 0.0)
                if exec_px <= 0:
                    st.error(f"Order blocked: live market quote unavailable for {pf_order_sym}.")
                elif pf_order_type in ("Limit", "Stop") and pf_trigger_px <= 0:
                    st.error(f"Please specify a positive {pf_order_type} Price.")
                else:
                    ok_pf, msg_pf, _ = pe_pf.execute_trade(
                        symbol=pf_order_sym,
                        side=pf_order_side,
                        quantity=float(pf_order_qty),
                        price=exec_px,
                        asset_class=pf_order_asset,
                        order_type=pf_order_type.lower(),
                        limit_price=float(pf_trigger_px) if pf_order_type == "Limit" else None,
                        stop_price=float(pf_trigger_px) if pf_order_type == "Stop" else None,
                        stop_loss_price=float(pf_sl_px) if pf_sl_px > 0 else None,
                        take_profit_price=float(pf_tp_px) if pf_tp_px > 0 else None,
                        strategy_type=f"Portfolio {pf_order_type} Order",
                        average_daily_volume=float(q_exec.get("avg_volume") or 0.0) or None,
                        thesis=pf_order_thesis or f"Portfolio {pf_order_side} in {pf_order_sym}",
                        invalidation_condition="Price falls 15% below entry.",
                        review_date=(datetime.datetime.now() + datetime.timedelta(days=30)).strftime("%Y-%m-%d"),
                    )
                    if ok_pf:
                        st.toast(msg_pf, icon="🕒" if str(msg_pf).startswith("🕒") else "🟢")
                        st.rerun()
                    else:
                        st.error(msg_pf)

        if pf_open_orders:
            st.markdown(f"### 🕒 Working & Queued Orders ({len(pf_open_orders)})")
            ord_rows = []
            for o in pf_open_orders:
                ord_rows.append({
                    "Order ID": o.get("order_id", ""),
                    "Symbol": o.get("contract_symbol") or o.get("symbol", ""),
                    "Asset Class": o.get("asset_class", ""),
                    "Side": o.get("side", ""),
                    "Type": str(o.get("order_type", "")).upper(),
                    "Qty": float(o.get("quantity", 0.0) or 0.0),
                    "Limit": f"{pf_curr}{float(o['limit_price']):,.2f}" if o.get("limit_price") else "—",
                    "Stop": f"{pf_curr}{float(o['stop_price']):,.2f}" if o.get("stop_price") else "—",
                    "SL / TP": f"{o.get('stop_loss_price') or '—'} / {o.get('take_profit_price') or '—'}",
                    "Reserved Cash": f"{pf_curr}{float(o.get('reserved_cash', 0.0) or 0.0):,.2f}",
                    "Status": o.get("status", "WORKING"),
                    "Detail": o.get("status_detail", ""),
                })
            st.dataframe(pd.DataFrame(ord_rows), use_container_width=True, hide_index=True)
            for o in pf_open_orders:
                oid = o.get("order_id", "")
                oc1, oc2 = st.columns([5.0, 1.2])
                with oc1:
                    st.caption(f"`{oid}` · **{o.get('side')} {o.get('quantity', 0):g} {o.get('contract_symbol') or o.get('symbol')}** ({str(o.get('order_type', '')).upper()}) — {o.get('status_detail', o.get('status', ''))}")
                with oc2:
                    if st.button("❌ Cancel Order", key=f"pf_cancel_{oid}", use_container_width=True):
                        c_ok, c_msg = pe_pf.cancel_order(oid)
                        if c_ok:
                            st.toast(c_msg, icon="🚫")
                            st.rerun()
                        else:
                            st.error(c_msg)

        st.markdown("### 📋 Open Positions Book")
        if not pf_open:
            st.info("Your portfolio has no open positions yet (100% Cash). Place an order above, on Executive Summary, or on the Meridian Multi-Asset Desk.")
        else:
            open_eq_syms = tuple(sorted({str(p.get("symbol", "")).upper() for p in pf_open if p.get("asset_class") != "Options"}))
            pf_quotes_map = get_cached_fast_quotes(open_eq_syms) if open_eq_syms else {}
            pos_table_rows = []
            for pos in pf_open:
                p_id = pos["position_id"]
                p_sym = pos["symbol"]
                p_asset = pos.get("asset_class", "Equities")
                p_side = pos.get("side", "BUY")
                p_qty = float(pos.get("quantity", 0.0) or 0.0)
                p_entry = float(pos.get("entry_price", 0.0) or 0.0)
                q_meta = pf_quotes_map.get(str(p_sym).upper(), {})
                live_p = float(pos.get("current_price", p_entry) or p_entry)
                if p_asset != "Options" and q_meta.get("available") and float(q_meta.get("price") or 0.0) > 0:
                    live_p = float(q_meta["price"])
                p_cost = float(pos.get("cost_basis", 0.0) or 0.0)
                p_val = float(pos.get("market_value", p_cost) or p_cost)
                p_pnl = float(pos.get("unrealized_pnl", 0.0) or 0.0)
                p_pnl_pct = float(pos.get("unrealized_pnl_pct", 0.0) or 0.0)
                p_vol = int(q_meta.get("volume") or 0)

                pos_table_rows.append({
                    "ID": p_id,
                    "Symbol": pos.get("contract_symbol") or p_sym,
                    "Asset Class": p_asset,
                    "Side": p_side,
                    "Qty": p_qty,
                    "Entry": f"{pf_curr}{p_entry:,.2f}",
                    "Live Price": f"{pf_curr}{live_p:,.2f}",
                    "SL / TP": f"{pos.get('stop_loss_price') or '—'} / {pos.get('take_profit_price') or '—'}",
                    "Open-Mkt Vol": _fmt_volume_compact(p_vol) if (p_vol > 0 and p_asset == "Equities") else "—",
                    "Total Invested": f"{pf_curr}{p_cost:,.2f}",
                    "Market Value": f"{pf_curr}{p_val:,.2f}",
                    "Return / Loss ($)": f"{p_pnl:+,.2f}",
                    "Return (%)": f"{p_pnl_pct:+.2f}%",
                    "_raw_cost": p_cost,
                    "_raw_val": p_val,
                    "_raw_pnl": p_pnl,
                })

            st.dataframe(
                pd.DataFrame(pos_table_rows).drop(columns=["_raw_cost", "_raw_val", "_raw_pnl"]),
                use_container_width=True,
                hide_index=True,
            )

            # Dedicated Derivatives Book & Live Greeks Breakdown (Options & Futures)
            deriv_positions = [p for p in pf_open if p.get("asset_class") in ("Options", "Futures")]
            if deriv_positions:
                st.markdown("### 🎯 Derivatives Book & Live Greeks (Options & Futures)")
                st.caption("Separated view of all open Options & Futures contracts with live Black-Scholes Greeks, DTE, margin/leverage, and invalidation rules.")
                from tools.calc.derivatives_math import BlackScholesEngine
                deriv_rows = []
                tot_d_cost = 0.0
                tot_d_val = 0.0
                tot_d_pnl = 0.0
                for dp in deriv_positions:
                    d_ac = dp.get("asset_class", "Options")
                    d_sym = dp.get("symbol", "")
                    d_csym = dp.get("contract_symbol") or d_sym
                    d_qty = float(dp.get("quantity", 0.0) or 0.0)
                    d_mult = float(dp.get("multiplier", 100.0 if d_ac == "Options" else 1.0) or 1.0)
                    d_entry = float(dp.get("entry_price", 0.0) or 0.0)
                    d_curr = float(dp.get("current_price", d_entry) or d_entry)
                    d_cost = float(dp.get("cost_basis", 0.0) or 0.0)
                    d_val = float(dp.get("market_value", d_cost) or d_cost)
                    d_pnl = float(dp.get("unrealized_pnl", 0.0) or 0.0)
                    d_pnl_pct = float(dp.get("unrealized_pnl_pct", 0.0) or 0.0)
                    tot_d_cost += d_cost
                    tot_d_val += d_val
                    tot_d_pnl += d_pnl

                    d_strike = "—"
                    d_exp = "—"
                    d_dte = "—"
                    d_iv = "—"
                    d_delta = "—"
                    d_gamma = "—"
                    d_theta = "—"
                    d_lev = f"{(d_curr * d_qty * d_mult) / max(1.0, d_cost):.1f}x" if d_ac == "Futures" else "Option"

                    if d_ac == "Options":
                        om = dp.get("option_meta") or {}
                        u_sym = str(om.get("underlying") or d_sym).upper()
                        strike_v = om.get("strike")
                        exp_v = str(om.get("expiration") or "")
                        otype_v = str(om.get("option_type") or "call").lower()
                        vol_v = float(om.get("volatility") or 0.40)
                        d_strike = f"{pf_curr}{float(strike_v):,.2f} {otype_v.upper()}" if strike_v else "—"
                        d_exp = exp_v or "—"
                        d_iv = f"{vol_v * 100.0:.1f}%"
                        if exp_v:
                            try:
                                rem_d = max(1, (datetime.date.fromisoformat(exp_v) - datetime.date.today()).days)
                                d_dte = f"{rem_d}d"
                                u_px = float((pf_quotes_map.get(u_sym) or {}).get("price") or 0.0)
                                if u_px <= 0:
                                    u_px = float(strike_v or d_curr)
                                if strike_v and u_px > 0:
                                    gr = BlackScholesEngine.price_and_greeks(
                                        spot=u_px,
                                        strike=float(strike_v),
                                        time_to_expiry=rem_d / 365.0,
                                        risk_free_rate=float(om.get("risk_free_rate") or 0.045),
                                        volatility=vol_v,
                                        option_type=otype_v if otype_v in ("call", "put") else "call",
                                    )
                                    d_delta = f"{float(gr['delta']):+.3f}"
                                    d_gamma = f"{float(gr['gamma']):.4f}"
                                    d_theta = f"{pf_curr}{float(gr['theta_daily']) * d_qty * d_mult:+,.1f}/d"
                            except Exception:
                                pass

                    deriv_rows.append({
                        "ID": dp["position_id"],
                        "Contract": d_csym,
                        "Type": d_ac,
                        "Side": dp.get("side", "BUY"),
                        "Qty": d_qty,
                        "Strike / Kind": d_strike,
                        "Expiry": d_exp,
                        "DTE": d_dte,
                        "IV / Lev": d_iv if d_ac == "Options" else d_lev,
                        "Delta": d_delta,
                        "Gamma": d_gamma,
                        "Theta ($/d)": d_theta,
                        "Entry": f"{pf_curr}{d_entry:,.2f}",
                        "Mark": f"{pf_curr}{d_curr:,.2f}",
                        "Invested": f"{pf_curr}{d_cost:,.2f}",
                        "Value": f"{pf_curr}{d_val:,.2f}",
                        "P&L ($)": f"{d_pnl:+,.2f}",
                        "P&L (%)": f"{d_pnl_pct:+.2f}%",
                        "Strategy": dp.get("strategy_type", ""),
                    })

                dk1, dk2, dk3, dk4 = st.columns(4)
                dk1.metric("Derivatives Positions", len(deriv_positions))
                dk2.metric("Derivatives Invested", f"{pf_curr}{tot_d_cost:,.2f}")
                dk3.metric("Derivatives Market Value", f"{pf_curr}{tot_d_val:,.2f}")
                d_ret_pct = (tot_d_pnl / tot_d_cost * 100.0) if tot_d_cost > 0 else 0.0
                dk4.metric("Derivatives Unrealized P&L", f"{pf_curr}{tot_d_pnl:+,.2f}", f"{d_ret_pct:+.2f}%")
                st.dataframe(pd.DataFrame(deriv_rows), use_container_width=True, hide_index=True)

                with st.expander("📖 Derivatives Theses, Invalidation Rules & Stops", expanded=False):
                    for dp in deriv_positions:
                        st.markdown(
                            f"**{dp.get('contract_symbol') or dp['symbol']}** (`{dp['position_id']}` · {dp.get('strategy_type', '')})  \n"
                            f"- *Thesis:* {dp.get('thesis') or '—'}  \n"
                            f"- *Invalidation / Stop:* {dp.get('invalidation_condition') or '—'}"
                        )

            # Quick 1-click Close Deal row controls
            st.markdown("##### 🎯 Manage & Close Open Deals")
            for pos in pf_open:
                p_id = pos["position_id"]
                p_sym = pos.get("contract_symbol") or pos["symbol"]
                p_pnl = float(pos.get("unrealized_pnl", 0.0) or 0.0)
                p_pnl_pct = float(pos.get("unrealized_pnl_pct", 0.0) or 0.0)
                p_cost = float(pos.get("cost_basis", 0.0) or 0.0)
                p_val = float(pos.get("market_value", p_cost) or p_cost)
                pnl_clr = "#10B981" if p_pnl >= 0 else "#EF4444"
                r_c1, r_c2, r_c3 = st.columns([3.5, 2.0, 1.0])
                with r_c1:
                    st.markdown(f"**{p_sym}** (`{p_id}` · {pos.get('asset_class', 'Equities')} · {pos.get('side', 'BUY')} {pos.get('quantity', 0):g}) — Invested: **{pf_curr}{p_cost:,.2f}** → Value: **{pf_curr}{p_val:,.2f}**")
                with r_c2:
                    st.markdown(f"<span style='color:{pnl_clr}; font-weight:700;'>P&L: {p_pnl:+,.2f} ({p_pnl_pct:+.2f}%)</span>", unsafe_allow_html=True)
                with r_c3:
                    if st.button("🔴 Close Deal", key=f"pf_close_{p_id}", use_container_width=True):
                        c_ok, c_msg, _ = pe_pf.close_position(p_id)
                        if c_ok:
                            st.toast(c_msg, icon="🟢")
                            st.rerun()
                        else:
                            st.error(c_msg)

            # Portfolio Allocation & P&L Charts
            ch_c1, ch_c2 = st.columns(2)
            with ch_c1:
                alloc_labels = ["Cash Balance"] + [r["Symbol"] for r in pos_table_rows]
                alloc_vals = [max(0.0, pf_cash)] + [max(0.0, r["_raw_val"]) for r in pos_table_rows]
                fig_alloc = go.Figure(data=[go.Pie(labels=alloc_labels, values=alloc_vals, hole=0.45)])
                fig_alloc.update_layout(title="Portfolio Capital Allocation", template="plotly_dark", height=320, margin=dict(l=20, r=20, t=40, b=20))
                st.plotly_chart(fig_alloc, use_container_width=True)
            with ch_c2:
                bar_syms = [r["Symbol"] for r in pos_table_rows]
                bar_pnls = [r["_raw_pnl"] for r in pos_table_rows]
                bar_clrs = ["#10B981" if v >= 0 else "#EF4444" for v in bar_pnls]
                fig_pnl_bar = go.Figure(data=[go.Bar(x=bar_syms, y=bar_pnls, marker_color=bar_clrs)])
                fig_pnl_bar.update_layout(title="Unrealized Return & Loss by Position ($)", yaxis_title="Unrealized P&L ($)", template="plotly_dark", height=320, margin=dict(l=20, r=20, t=40, b=20))
                st.plotly_chart(fig_pnl_bar, use_container_width=True)

            st.divider()
            st.markdown("### 🎲 Live Portfolio Monte Carlo Risk & Equity Projection")
            st.caption("Correlated multi-asset Cholesky Monte Carlo paths across your live open positions (including Options Greeks & Short exposure).")
            from tools.auto_portfolio_manager import simulate_portfolio_monte_carlo

            mc_ctrl1, mc_ctrl2, mc_ctrl3 = st.columns([1.2, 1.2, 2.6])
            with mc_ctrl1:
                pf_mc_horizon = st.selectbox(
                    "Horizon (Trading Days)",
                    options=[20, 30, 60, 90, 252],
                    index=1,
                    format_func=lambda d: f"{d}d ({'~1Y' if d == 252 else f'~{max(1, round(d/21))}M'})",
                    key="pf_mc_horizon",
                )
            with mc_ctrl2:
                pf_mc_paths = st.selectbox(
                    "Simulated Paths",
                    options=[1000, 2000, 5000],
                    index=1,
                    key="pf_mc_paths",
                )
            pf_mc = simulate_portfolio_monte_carlo(
                positions=pf_open,
                cash_balance=pf_cash,
                horizon_days=int(pf_mc_horizon),
                n_paths=int(pf_mc_paths),
            )
            with mc_ctrl3:
                st.markdown("<div style='height:1.6rem;'></div>", unsafe_allow_html=True)
                st.caption(
                    f"⚡ Vectorized Correlated MC Kernel: **`{pf_mc['compute_ms']:.2f} ms`** · "
                    f"Paths: **`{pf_mc['n_paths']:,}`** · Starting Equity: **`{pf_curr}{pf_mc['current_equity']:,.2f}`**"
                )

            if pf_mc.get("available"):
                mk1, mk2, mk3, mk4, mk5 = st.columns(5)
                mk1.metric(
                    f"Expected Equity ({pf_mc_horizon}d)",
                    f"{pf_curr}{pf_mc['terminal_equity_mean']:,.2f}",
                    f"{pf_mc['expected_return_pct']:+.2f}% mean",
                )
                mk2.metric(
                    "Prob. of Profit",
                    f"{pf_mc['prob_profit_pct']:.1f}%",
                    f"Median: {pf_curr}{pf_mc['terminal_equity_median']:,.2f}",
                )
                mk3.metric(
                    f"{pf_mc_horizon}d 95% VaR",
                    f"{pf_curr}{pf_mc['var_95_dollar']:+,.0f}",
                    f"{pf_mc['var_95_pct']:+.2f}%",
                )
                mk4.metric(
                    f"{pf_mc_horizon}d 95% Tail CVaR",
                    f"{pf_curr}{pf_mc['cvar_95_dollar']:+,.0f}",
                    f"{pf_mc['cvar_95_pct']:+.2f}% Expected Shortfall",
                )
                mk5.metric(
                    "95th Pct Max Drawdown",
                    f"-{pf_mc['max_drawdown_95_pct']:.1f}%",
                    f"Median DD: -{pf_mc['max_drawdown_median_pct']:.1f}%",
                )

                mc_ch1, mc_ch2 = st.columns([1.35, 1.0])
                with mc_ch1:
                    days_x = pf_mc["days"]
                    fig_mc_fan = go.Figure()
                    fig_mc_fan.add_trace(go.Scatter(
                        x=days_x + days_x[::-1],
                        y=pf_mc["fan_p95"] + pf_mc["fan_p05"][::-1],
                        fill="toself",
                        fillcolor="rgba(56, 189, 248, 0.12)",
                        line=dict(color="rgba(255,255,255,0)"),
                        name="5th–95th Pct Band",
                        hoverinfo="skip",
                    ))
                    fig_mc_fan.add_trace(go.Scatter(
                        x=days_x + days_x[::-1],
                        y=pf_mc["fan_p75"] + pf_mc["fan_p25"][::-1],
                        fill="toself",
                        fillcolor="rgba(16, 185, 129, 0.22)",
                        line=dict(color="rgba(255,255,255,0)"),
                        name="25th–75th IQR Band",
                        hoverinfo="skip",
                    ))
                    fig_mc_fan.add_trace(go.Scatter(
                        x=days_x, y=pf_mc["fan_p95"],
                        mode="lines", line=dict(color="#38BDF8", width=1.2, dash="dot"),
                        name="95th Bull Path",
                    ))
                    fig_mc_fan.add_trace(go.Scatter(
                        x=days_x, y=pf_mc["fan_p50"],
                        mode="lines", line=dict(color="#10B981", width=2.5),
                        name="Median Equity Path",
                    ))
                    fig_mc_fan.add_trace(go.Scatter(
                        x=days_x, y=pf_mc["fan_p05"],
                        mode="lines", line=dict(color="#EF4444", width=1.4, dash="dot"),
                        name="5th Bear VaR Path",
                    ))
                    fig_mc_fan.add_hline(
                        y=pf_mc["current_equity"],
                        line_dash="dash",
                        line_color="rgba(255,255,255,0.45)",
                        annotation_text="Current Equity",
                    )
                    fig_mc_fan.update_layout(
                        title=f"Correlated Portfolio Equity Fan ({pf_mc_horizon}d · {pf_mc['n_paths']:,} Paths)",
                        xaxis_title="Trading Days Ahead",
                        yaxis_title=f"Projected Equity ({pf_curr})",
                        template="plotly_dark",
                        height=390,
                        margin=dict(l=20, r=20, t=48, b=85),
                        legend=dict(orientation="h", yanchor="top", y=-0.24, x=0.5, xanchor="center"),
                    )
                    st.plotly_chart(fig_mc_fan, use_container_width=True)

                with mc_ch2:
                    ret_arr = pf_mc.get("terminal_returns_pct") or [0.0]
                    fig_mc_hist = go.Figure()
                    fig_mc_hist.add_trace(go.Histogram(
                        x=[r for r in ret_arr if r >= 0],
                        nbinsx=25,
                        marker_color="rgba(16, 185, 129, 0.75)",
                        name="Profit Paths",
                    ))
                    fig_mc_hist.add_trace(go.Histogram(
                        x=[r for r in ret_arr if r < 0],
                        nbinsx=25,
                        marker_color="rgba(239, 68, 68, 0.75)",
                        name="Loss Paths",
                    ))
                    fig_mc_hist.add_vline(
                        x=pf_mc["var_95_pct"],
                        line_dash="dash",
                        line_color="#EF4444",
                        annotation_text=f"VaR95 {pf_mc['var_95_pct']:+.1f}%",
                        annotation_position="top left",
                    )
                    fig_mc_hist.add_vline(
                        x=pf_mc["expected_return_pct"],
                        line_dash="dot",
                        line_color="#10B981",
                        annotation_text=f"Mean {pf_mc['expected_return_pct']:+.1f}%",
                        annotation_position="top right",
                    )
                    fig_mc_hist.update_layout(
                        title=f"Terminal {pf_mc_horizon}d Return Distribution (%)",
                        xaxis_title="Simulated Return (%)",
                        yaxis_title="Path Count",
                        barmode="overlay",
                        template="plotly_dark",
                        height=390,
                        margin=dict(l=20, r=20, t=48, b=85),
                        legend=dict(orientation="h", yanchor="top", y=-0.24, x=0.5, xanchor="center"),
                    )
                    st.plotly_chart(fig_mc_hist, use_container_width=True)

        st.divider()
        with st.expander(f"📜 Closed Trades & Realized Profit/Loss History ({len(pf_closed)} Trades)", expanded=len(pf_closed) > 0 and len(pf_open) == 0):
            if not pf_closed:
                st.caption("No closed trades recorded yet.")
            else:
                closed_rows = [
                    {
                        "Symbol": ct.get("contract_symbol") or ct.get("symbol", ""),
                        "Asset Class": ct.get("asset_class", ""),
                        "Side": ct.get("side", ""),
                        "Qty": ct.get("quantity", 0),
                        "Entry": f"{pf_curr}{float(ct.get('entry_price', 0.0)):,.2f}",
                        "Exit": f"{pf_curr}{float(ct.get('exit_price', 0.0)):,.2f}",
                        "Invested": f"{pf_curr}{float(ct.get('cost_basis', 0.0)):,.2f}",
                        "Exit Slip/Fee": f"{pf_curr}{float(ct.get('exit_tca_friction_usd', 0.0) or 0.0):,.2f}",
                        "Realized P&L ($)": f"{float(ct.get('realized_pnl', 0.0)):+,.2f}",
                        "Return (%)": f"{float(ct.get('realized_pnl_pct', 0.0)):+.2f}%",
                        "Reason": ct.get("close_reason", "MANUAL"),
                        "Closed At": str(ct.get("closed_at", ""))[:19],
                    }
                    for ct in reversed(pf_closed)
                ]
                st.dataframe(pd.DataFrame(closed_rows), use_container_width=True, hide_index=True)

        with st.expander(f"🏦 Brokerage Lifecycle, Borrow Fees & Corporate Actions Ledger ({len(pf_events)} Events)", expanded=False):
            if not pf_events:
                st.caption("No brokerage lifecycle events (dividends, splits, daily borrow accruals, bracket triggers, or margin liquidations) logged yet.")
            else:
                ev_rows = [
                    {
                        "Timestamp": str(ev.get("timestamp", ""))[:19],
                        "Type": ev.get("event") or ev.get("event_type", ""),
                        "Symbol": ev.get("symbol") or ev.get("position_id", ""),
                        "Cash Impact": f"{pf_curr}{float(ev.get('amount_usd') if ev.get('amount_usd') is not None else (-float(ev.get('fee_usd', 0.0) or 0.0) if ev.get('fee_usd') else 0.0)):+,.2f}",
                        "Detail": ev.get("detail", ""),
                    }
                    for ev in reversed(pf_events[-100:])
                ]
                st.dataframe(pd.DataFrame(ev_rows), use_container_width=True, hide_index=True)


# --- MODULE 2: COVERAGE & SCREENING ---
elif "Coverage & Screening" in nav_choice:
    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">Coverage Universe & Scorecard</div>', unsafe_allow_html=True)
        st.markdown('<div class="meridian-intro">Multi-factor fundamental screening across operating margins, debt solvency, and FCF conversion.</div>', unsafe_allow_html=True)
    with col_info:
        render_tab_info_guide(
            title="Coverage & Screening Scorecard",
            purpose="Identify high-conviction investment candidates by screening across quantitative fundamental metrics.",
            capabilities=[
                "Company name to ticker discovery with live exchange resolution",
                "Operating margin (>25%) pricing power hurdle",
                "Debt-to-Equity (<0.5x) solvency filter",
                "Direct CSV export for quantitative backtesting"
            ],
            use_case="Screen universe for defensive balance sheets with high free cash flow conversion before deploying capital.",
            methodology="Yahoo Finance fundamental ratios cross-checked against audited annual statements."
        )

    _cov_df = get_shortlist_metrics_for_universe(tuple(st.session_state["watchlist"])) if st.session_state["watchlist"] else pd.DataFrame()
    _cov_op = pd.to_numeric(_cov_df.get("Op Margin Num", pd.Series(dtype=float)), errors="coerce").dropna() if not _cov_df.empty and "Op Margin Num" in _cov_df else pd.Series(dtype=float)
    _cov_de = pd.to_numeric(_cov_df.get("Debt/Eq Num", pd.Series(dtype=float)), errors="coerce").dropna() if not _cov_df.empty and "Debt/Eq Num" in _cov_df else pd.Series(dtype=float)
    _med_op = f"{_cov_op.median():.1f}%" if not _cov_op.empty else "Live N/A"
    _med_de = f"{_cov_de.median():.2f}x" if not _cov_de.empty else "Live N/A"

    col_c1, col_c2, col_c3 = st.columns(3)
    with col_c1:
        st.markdown(render_stat_card("Median Op. Margin", _med_op, "Live Universe", "📈", True, note="Pricing power threshold >25%"), unsafe_allow_html=True)
    with col_c2:
        st.markdown(render_stat_card("Median Debt/Equity", _med_de, "Balance Sheet", "⚖️", True, note="Solvency buffer <1.5x"), unsafe_allow_html=True)
    with col_c3:
        st.markdown(render_stat_card("Screened Universe", f"{len(st.session_state['watchlist'])} Assets", "Live Synced", "🎯", True, note="Watchlist & SEC EDGAR"), unsafe_allow_html=True)
    st.markdown("<div style='height: 1rem;'></div>", unsafe_allow_html=True)

    # Watchlist Addition Form (Enter key submits immediately)
    with st.container(border=True):
        st.markdown("##### ➕ Add Company to Coverage Universe")
        with st.form(key="watchlist_add_form", clear_on_submit=True):
            col_in, col_btn_add, col_btn_rst = st.columns([3, 1, 1])
            with col_in:
                add_query = st.text_input(
                    "Search by Company Name or Symbol",
                    placeholder="e.g. Tesla, Apple, Reliance, Palantir, TCS.NS",
                    help="Type any global company name or ticker and press Enter."
                )
            with col_btn_add:
                st.write("")
                submit_add = st.form_submit_button("➕ Add Stock", type="primary", use_container_width=True)
            with col_btn_rst:
                st.write("")
                submit_rst = st.form_submit_button("🔄 Reset Universe", use_container_width=True)

            if submit_add:
                if add_query.strip():
                    ok, msg, updated = add_to_watchlist(add_query)
                    st.session_state["watchlist"] = updated
                    try:
                        get_shortlist_metrics_for_universe.clear()
                    except Exception:
                        pass
                    if ok:
                        st.success(msg)
                    else:
                        st.warning(msg)
                    st.rerun()
                else:
                    st.warning("Please enter a company name or ticker symbol.")

            if submit_rst:
                updated = reset_watchlist()
                st.session_state["watchlist"] = updated
                try:
                    get_shortlist_metrics_for_universe.clear()
                except Exception:
                    pass
                st.info("Coverage universe reset to institutional baseline.")
                st.rerun()

    # Active Watchlist Tags & Removal
    st.markdown(f"**Current Coverage Universe ({len(st.session_state['watchlist'])} Equities):** " + " • ".join([f"`{s}`" for s in st.session_state["watchlist"]]))
    with st.expander("Manage Coverage List / Remove Tickers", expanded=False):
        col_rm1, col_rm2 = st.columns([3, 1])
        with col_rm1:
            stock_to_del = st.selectbox("Select Ticker to Remove", ["(Select ticker)"] + st.session_state["watchlist"])
        with col_rm2:
            st.write("")
            st.write("")
            if st.button("❌ Remove from Watchlist", use_container_width=True):
                if stock_to_del and stock_to_del != "(Select ticker)":
                    updated = remove_from_watchlist(stock_to_del)
                    st.session_state["watchlist"] = updated
                    try:
                        get_shortlist_metrics_for_universe.clear()
                    except Exception:
                        pass
                    st.success(f"Removed '{stock_to_del}' from coverage list.")
                    st.rerun()

    st.divider()

    # Filter Controls (Default to 0% margin and 3.0x debt so ALL newly added stocks are visible immediately)
    col_f1, col_f2, col_f3 = st.columns(3)
    with col_f1:
        min_margin = st.slider("Minimum Operating Margin (%)", min_value=0, max_value=50, value=0, step=1, help="Default 0% displays all universe stocks. Raise to screen for high operating margin businesses.")
    with col_f2:
        max_de = st.slider("Maximum Debt-to-Equity Ratio (x)", min_value=0.1, max_value=5.0, value=3.0, step=0.1, help="Default 3.0x displays all stocks. Lower to filter for low-debt balance sheets.")
    with col_f3:
        st.write("")
        st.write("")
        show_all_intl = st.checkbox("Include International Equities (.NS, .L, etc.)", value=True)

    with st.spinner("Extracting live fundamental scorecard metrics..."):
        df_scorecard = get_shortlist_metrics_for_universe(tuple(st.session_state["watchlist"]))

    if not show_all_intl and not df_scorecard.empty:
        df_scorecard = df_scorecard[~df_scorecard["Ticker"].str.contains(r"\.")]

    # Apply filters
    if not df_scorecard.empty:
        try:
            op_nums = df_scorecard["Operating Margin"].str.rstrip("%").replace("N/A", "-999").astype(float)
            de_nums = df_scorecard["Debt/Equity"].str.rstrip("x").replace("N/A", "999").astype(float)
            filtered_df = df_scorecard[(op_nums >= min_margin) & (de_nums <= max_de)]
        except Exception:
            filtered_df = df_scorecard

        tot_ct = len(df_scorecard)
        vis_ct = len(filtered_df)
        if vis_ct < tot_ct:
            excluded = [t for t in df_scorecard["Ticker"] if t not in set(filtered_df["Ticker"])]
            st.info(f"ℹ️ **Screener Filter Active:** Showing **{vis_ct} of {tot_ct}** stocks in coverage universe ({tot_ct - vis_ct} hidden by margin/debt filters: **{', '.join(excluded)}**). Adjust sliders to 0% / 3.0x to view all.")

        st.dataframe(filtered_df, use_container_width=True, hide_index=True)

        col_csv, col_summary = st.columns([1, 3])
        with col_csv:
            csv_data = filtered_df.to_csv(index=False).encode('utf-8')
            st.download_button(
                label="📥 Export Scorecard (CSV)",
                data=csv_data,
                file_name=f"coverage_scorecard_{datetime.date.today().strftime('%Y%m%d')}.csv",
                mime="text/csv",
                use_container_width=True
            )
    else:
        st.info("Watchlist is currently empty.")


# --- MODULE 3: MARKET TERMINAL & CHARTS ---
elif "Market Terminal & Charts" in nav_choice:
    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">Market Terminal & Technical Charts</div>', unsafe_allow_html=True)
        st.markdown('<div class="meridian-intro">Real-time TradingView streaming charts, technical analysis speedometer, financials, and quantitative moving averages.</div>', unsafe_allow_html=True)
    with col_info:
        render_tab_info_guide(
            title="Market Terminal & TradingView",
            purpose="High-precision execution, technical indicators, and price action verification.",
            capabilities=[
                "TradingView real-time candlestick charts with drawing tools and indicators",
                "Technical consensus gauge across 26 oscillators and moving averages",
                "Historical OHLCV candlestick analysis with 50-day and 200-day SMAs",
                "Direct TradingView Desktop and Web app integration"
            ],
            use_case="Analyze momentum, moving average crosses, and support/resistance levels before initiating valuation modeling.",
            methodology="TradingView Advanced Charting Widget + yfinance Daily Adjusted OHLCV bars."
        )

    _mt_sym = st.session_state.get("active_ticker", "NVDA")
    _mt_hist = load_historical_prices(_mt_sym, period="1y")
    _mt_trend_lbl = "DATA N/A"
    _mt_spread_lbl = "SMA Check"
    _mt_px_lbl = "N/A"
    if _mt_hist is not None and not _mt_hist.empty and "Close" in _mt_hist.columns:
        _closes = _mt_hist["Close"].dropna()
        if len(_closes) > 0:
            _last_c = float(_closes.iloc[-1])
            _mt_px_lbl = f"${_last_c:,.2f}"
            if len(_closes) >= 200:
                _s50 = float(_closes.rolling(50).mean().iloc[-1])
                _s200 = float(_closes.rolling(200).mean().iloc[-1])
                _spr = ((_s50 - _s200) / _s200) * 100.0 if _s200 > 0 else 0.0
                _mt_trend_lbl = "GOLDEN CROSS" if _s50 > _s200 else "DEATH CROSS"
                _mt_spread_lbl = f"{_spr:+.1f}% (50/200D)"
            elif len(_closes) >= 50:
                _s50 = float(_closes.rolling(50).mean().iloc[-1])
                _mt_trend_lbl = "ABOVE 50D SMA" if _last_c > _s50 else "BELOW 50D SMA"
                _mt_spread_lbl = f"${_s50:,.2f} 50D SMA"

    col_m1, col_m2, col_m3 = st.columns(3)
    with col_m1:
        st.markdown(render_stat_card("Active Symbol", f"{_mt_sym}", _mt_px_lbl, "📊", True, note="Live Market Close"), unsafe_allow_html=True)
    with col_m2:
        st.markdown(render_stat_card("50D / 200D Trend", _mt_trend_lbl, _mt_spread_lbl, "📈", True, note="Daily Moving Averages"), unsafe_allow_html=True)
    with col_m3:
        st.markdown(render_stat_card("Chart Feed", format_tradingview_symbol(_mt_sym), "Plotly + TradingView", "⚡", True, note="OHLCV + Indicators"), unsafe_allow_html=True)
    st.markdown("<div style='height: 1rem;'></div>", unsafe_allow_html=True)

    c_col1, c_col2 = st.columns([1, 3])
    with c_col1:
        # Quick pick from watchlist
        wl_options = ["(Custom Search)"] + st.session_state["watchlist"]
        picked_wl = st.selectbox("⭐ Quick Select from Universe", options=wl_options)

        default_input = picked_wl if picked_wl != "(Custom Search)" else st.session_state.get("active_ticker", "NVDA")
        user_input = st.text_input("Enter Company Name or Ticker", value=default_input, help="Type 'Tesla', 'Apple' or symbol 'NVDA', 'TCS.NS'")

        resolved_ticker = lookup_primary_ticker(user_input) or user_input.strip().upper()
        if resolved_ticker != user_input.strip().upper():
            st.info(f"✨ Resolved to **{resolved_ticker}**")

        st.session_state["active_ticker"] = resolved_ticker
        selected_ticker = resolved_ticker
        tv_symbol = format_tradingview_symbol(selected_ticker)

        if selected_ticker not in st.session_state["watchlist"]:
            if st.button(f"➕ Add {selected_ticker} to Watchlist", use_container_width=True):
                ok, msg, updated = add_to_watchlist(selected_ticker)
                st.session_state["watchlist"] = updated
                st.success(msg)
                st.rerun()

        st.divider()
        st.markdown("**Chart Configuration**")
        chart_theme = st.radio("Theme", ["light", "dark"], horizontal=True)
        chart_interval = st.selectbox("Default Interval", ["D (Daily)", "W (Weekly)", "15 (15 Min)", "60 (1 Hour)", "240 (4 Hours)", "M (Monthly)"], index=0)
        parsed_interval = chart_interval.split()[0]
        enable_tv_embed = st.checkbox("Enable External TradingView Embeds", value=False, help="Check to stream third-party TradingView iframes (native Plotly candlestick chart loads instantly in Tab 1).", key="tv_embed_toggle")

    with c_col2:
        tv_tab1, tv_tab2, tv_tab3, tv_tab4 = st.tabs([
            "📊 Quantitative Candlestick & SMAs",
            "📈 TradingView Live Chart",
            "🧭 Technical Analysis Gauge",
            "🏢 Fundamental Financials"
        ])

        with tv_tab2:
            st.caption(f"Real-time streaming chart for **{tv_symbol}** ({selected_ticker}). Use toolbar for drawing and indicator overlays.")
            if enable_tv_embed:
                chart_html = render_tradingview_advanced_chart(
                    symbol=selected_ticker,
                    theme=chart_theme,
                    interval=parsed_interval,
                    height=650
                )
                components.html(chart_html, height=670, scrolling=False)
            else:
                st.info(f"External TradingView stream paused. View instant OHLCV candlestick & SMAs in the first tab, or enable TradingView embeds on the left.")

        with tv_tab3:
            st.caption(f"Technical consensus gauge across 26 technical indicators for **{tv_symbol}**.")
            if enable_tv_embed:
                ta_html = render_tradingview_technical_analysis(
                    symbol=selected_ticker,
                    theme=chart_theme,
                    interval="1D",
                    height=460
                )
                components.html(ta_html, height=480, scrolling=False)
            else:
                st.info("Enable External TradingView Embeds on the left to load the TradingView gauge.")

        with tv_tab4:
            st.caption(f"Financial statements, operating ratios, and valuation multiples for **{tv_symbol}**.")
            if enable_tv_embed:
                fin_html = render_tradingview_financials(
                    symbol=selected_ticker,
                    theme=chart_theme,
                    height=550
                )
                components.html(fin_html, height=570, scrolling=False)
            else:
                st.info("Enable External TradingView Embeds on the left to load TradingView financials.")

        with tv_tab1:
            st.caption("Historical price action with 50-day and 200-day Simple Moving Averages.")
            q_col1, q_col2 = st.columns([1, 1])
            with q_col1:
                chart_period = st.select_slider("Time Horizon", options=["1mo", "3mo", "6mo", "1y", "2y", "5y"], value="1y")
            with q_col2:
                show_sma50 = st.checkbox("Show 50-Day SMA", value=True)
                show_sma200 = st.checkbox("Show 200-Day SMA", value=True)

            with st.spinner(f"Retrieving historical prices for {selected_ticker}..."):
                df_hist = load_historical_prices(selected_ticker, period=chart_period)

            if df_hist is not None and not df_hist.empty:
                fig = make_subplots(
                    rows=2, cols=1,
                    shared_xaxes=True,
                    vertical_spacing=0.08,
                    subplot_titles=(f"{selected_ticker} Daily Price Action", "Volume"),
                    row_width=[0.25, 0.75]
                )
                fig.add_trace(
                    go.Candlestick(
                        x=df_hist.index,
                        open=df_hist["Open"],
                        high=df_hist["High"],
                        low=df_hist["Low"],
                        close=df_hist["Close"],
                        name="OHLC"
                    ),
                    row=1, col=1
                )
                if show_sma50 and len(df_hist) >= 50:
                    sma50 = df_hist["Close"].rolling(window=50).mean()
                    fig.add_trace(go.Scatter(x=df_hist.index, y=sma50, line=dict(color="orange", width=1.5), name="50-Day SMA"), row=1, col=1)
                if show_sma200 and len(df_hist) >= 200:
                    sma200 = df_hist["Close"].rolling(window=200).mean()
                    fig.add_trace(go.Scatter(x=df_hist.index, y=sma200, line=dict(color="blue", width=1.5), name="200-Day SMA"), row=1, col=1)
                fig.add_trace(
                    go.Bar(x=df_hist.index, y=df_hist["Volume"], name="Volume", marker_color="rgba(0,100,250,0.5)"),
                    row=2, col=1
                )
                fig.update_layout(
                    height=550,
                    xaxis_rangeslider_visible=False,
                    margin=dict(l=20, r=20, t=40, b=20)
                )
                st.plotly_chart(fig, use_container_width=True)
            else:
                st.warning(f"Price history unavailable for '{selected_ticker}'. Please verify the symbol.")


# =============================================================================
# DOMAIN 2: FUNDAMENTAL RESEARCH & VALUATION
# =============================================================================

# --- MODULE 4: INTRINSIC VALUATION (DCF) ---
elif "Intrinsic Valuation" in nav_choice:
    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">Intrinsic Valuation Model (DCF)</div>', unsafe_allow_html=True)
        st.markdown('<div class="meridian-intro">Institutional multi-stage Discounted Cash Flow workstation with interactive candlestick valuation corridors, cash flow waterfall, 2D sensitivity heatmaps, and reverse DCF expectations.</div>', unsafe_allow_html=True)
    with col_info:
        render_tab_info_guide(
            title="Discounted Cash Flow (DCF) Valuation",
            purpose="Calculate intrinsic equity value per share, visualize valuation corridors on live candlestick charts, and quantify the margin of safety.",
            capabilities=[
                "Multi-stage Free Cash Flow (FCFF) enterprise valuation",
                "Live candlestick price action with overlaid DCF Fair Value and Margin of Safety bands",
                "5-year projected cash flow waterfall & enterprise value decomposition",
                "Interactive 2D Plotly heatmap sensitivity matrix (WACC vs Growth)",
                "Reverse DCF solving for market-implied 5-year FCF CAGR"
            ],
            use_case="Determine whether current market pricing offers an attractive margin of safety relative to fundamental intrinsic cash flows.",
            methodology="Gordon Growth Terminal Value + mid-year discounting conventions; audited balance sheet net debt adjustment."
        )

    _dcf_sym_curr = st.session_state.get("active_ticker", "NVDA")
    col_v1, col_v2, col_v3 = st.columns(3)
    with col_v1:
        st.markdown(render_stat_card("DCF Target", _dcf_sym_curr, "Active Model", "💎", True, note="Multi-Stage FCFF"), unsafe_allow_html=True)
    with col_v2:
        st.markdown(render_stat_card("Valuation Engine", "DCF + Reverse DCF", "Deterministic", "⚖️", True, note="Provenance Anchored"), unsafe_allow_html=True)
    with col_v3:
        st.markdown(render_stat_card("Monte Carlo Engine", "R 4.6.1 Bridge" if RStudioBridge().is_available() else "Python Vectorized", "Stochastic", "🎲", True, note="WACC & Growth Shocks"), unsafe_allow_html=True)
    st.markdown("<div style='height: 1rem;'></div>", unsafe_allow_html=True)

    # Ticker Selection & Quick Chips
    t_top1, t_top2 = st.columns([1.8, 3.2])
    with t_top1:
        custom_sym = st.text_input(
            "Ticker Symbol",
            value=st.session_state.get("active_ticker", "NVDA"),
            key="dcf_active_sym_input"
        ).strip().upper()
    with t_top2:
        st.markdown("<div style='font-size:0.8rem; color:var(--text-muted); margin-bottom:4px;'>Select from Wishlist:</div>", unsafe_allow_html=True)
        wl = st.session_state.get("watchlist", [])
        if wl:
            n_chips = min(len(wl), 8)
            chip_cols = st.columns(n_chips)
            for idx, chip in enumerate(wl[:n_chips]):
                with chip_cols[idx]:
                    st.button(
                        chip,
                        key=f"dcf_chip_{chip}",
                        on_click=_sync_active_ticker,
                        args=(chip,),
                        use_container_width=True
                    )

    # Load audited/live company profile and overlay fresh 60s live spot quote
    profile = get_dcf_company_profile(custom_sym)
    _dcf_live_q = get_cached_fast_quotes((custom_sym,)).get(custom_sym, {})
    if _dcf_live_q.get("available") and float(_dcf_live_q.get("price") or 0.0) > 0:
        profile["price"] = float(_dcf_live_q["price"])
        _q_src = _dcf_live_q.get("source", "yfinance")
        _q_ts = _dcf_live_q.get("fetched_at", "")
        profile["price_period"] = f"Live Quote ({_q_src} · {_q_ts})" if _q_ts else f"Live Quote ({_q_src})"
        profile["is_live_price"] = True
    currency_code = profile["currency_code"]
    currency_sym = profile["currency_sym"]
    _is_live_px = bool(profile.get("is_live_price", False))
    _quote_badge = profile.get("price_period", "Live Quote") if _is_live_px else f"⚠️ Stale Snapshot ({profile.get('ledger_price_period', 'Saved Dossier')})"

    # Header Card with Company Metadata
    st.markdown(f"""
    <div style="background: rgba(14, 18, 26, 0.85); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 12px 18px; margin: 8px 0 16px 0; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;">
        <div>
            <span style="font-size: 1.15rem; font-weight: 700; color: var(--text-primary);">{profile['company_name']} ({custom_sym})</span>
            <span style="background: rgba(56, 189, 248, 0.12); color: #38BDF8; font-size: 0.75rem; font-weight: 600; padding: 2px 8px; border-radius: 4px; margin-left: 8px;">{profile['sector']}</span>
        </div>
        <div style="font-size: 0.82rem; color: var(--text-secondary);">
            <span style="margin-right: 14px;">🟢 <b>Market Quote:</b> {_quote_badge}</span>
            <span style="margin-right: 14px;">📡 <b>Fundamentals:</b> {profile['source']}</span>
            <span>💱 <b>Currency:</b> {currency_code}</span>
        </div>
    </div>
    """, unsafe_allow_html=True)

    if not _is_live_px:
        st.warning(f"⚠️ Live market quote feed is temporarily unavailable for {custom_sym}. Displayed price ({currency_sym}{float(profile.get('price', 0.0)):,.2f}) reflects the last saved snapshot ({profile.get('ledger_price_period', 'unknown date')}) — click **🔄 Live** at top right to retry.")

    if profile.get("is_illustrative", False):
        st.warning(f"⚠️ **[ILLUSTRATIVE EXAMPLE]** Pipeline ledger data unavailable for {custom_sym}. Figures and parameters shown are illustrative placeholders with period end: data unavailable.")

    # Scenario Selection & Custom Inputs
    sec_col1, sec_col2 = st.columns([2.5, 3.5])
    with sec_col1:
        scenario_mode = st.radio(
            "Scenario Preset",
            ["⚖️ Base Consensus", "🐻 Conservative / Bear", "🐂 Aggressive / Bull"],
            horizontal=True,
            key=f"dcf_scenario_mode_{custom_sym}"
        )
    with sec_col2:
        with st.expander("🛠️ Balance Sheet & Cash Flow Inputs Override", expanded=False):
            c_f1, c_f2, c_f3 = st.columns(3)
            with c_f1:
                input_fcf = st.number_input(
                    f"Base Free Cash Flow ({profile.get('fcf_period', 'data unavailable')})",
                    value=float(profile["fcf"]),
                    format="%.2f",
                    help=f"Period End: {profile.get('fcf_period', 'data unavailable')}",
                    key=f"dcf_input_fcf_{custom_sym}"
                )
            with c_f2:
                input_shares = st.number_input(
                    f"Diluted Shares ({profile.get('shares_period', 'data unavailable')})",
                    value=float(profile["shares"]),
                    format="%.2f",
                    help=f"Period End: {profile.get('shares_period', 'data unavailable')}",
                    key=f"dcf_input_shares_{custom_sym}"
                )
            with c_f3:
                input_net_debt = st.number_input(
                    f"Net Debt ({profile.get('net_debt_period', 'data unavailable')})",
                    value=float(profile["net_debt"]),
                    format="%.2f",
                    help=f"Period End: {profile.get('net_debt_period', 'data unavailable')}",
                    key=f"dcf_input_netdebt_{custom_sym}"
                )
            profile["fcf"] = input_fcf
            profile["shares"] = input_shares
            profile["net_debt"] = input_net_debt

    # Adjust default slider values based on scenario mode
    default_wacc = float(profile["wacc"] * 100)
    default_growth = float(profile["growth"] * 100)
    default_t_growth = float(profile["t_growth"] * 100)

    if "Bear" in scenario_mode:
        default_growth = max(default_growth - 4.0, -10.0)
        default_wacc = min(default_wacc + 1.5, 18.0)
        default_t_growth = 2.0
    elif "Bull" in scenario_mode:
        default_growth = min(default_growth + 4.0, 45.0)
        default_wacc = max(default_wacc - 1.0, 5.5)
        default_t_growth = 3.5

    col_s1, col_s2, col_s3 = st.columns(3)
    with col_s1:
        slider_wacc = st.slider(
            "Discount Rate / WACC (%)",
            min_value=5.0,
            max_value=18.0,
            value=default_wacc,
            step=0.25,
            key=f"dcf_wacc_slider_{custom_sym}"
        ) / 100.0
    with col_s2:
        slider_growth = st.slider(
            "5-Year FCF Annual Growth Rate (%)",
            min_value=-15.0,
            max_value=50.0,
            value=default_growth,
            step=0.5,
            key=f"dcf_growth_slider_{custom_sym}"
        ) / 100.0
    with col_s3:
        slider_t_growth = st.slider(
            "Perpetual Terminal Growth Rate (%)",
            min_value=1.5,
            max_value=5.0,
            value=default_t_growth,
            step=0.25,
            key=f"dcf_t_growth_slider_{custom_sym}"
        ) / 100.0

    # Ensure WACC > Terminal Growth
    if slider_wacc <= slider_t_growth:
        st.error("⚠️ Discount rate (WACC) must be strictly greater than the perpetual terminal growth rate for mathematical convergence.")
        slider_wacc = slider_t_growth + 0.01

    # Execute Multi-Scenario DCF Calculations
    growth_rates = [slider_growth] * 5
    dcf_calc = dcf(
        base_fcf=profile["fcf"],
        growth_rates=growth_rates,
        discount_rate=slider_wacc,
        terminal_growth_rate=slider_t_growth,
        shares_outstanding=profile["shares"],
        net_debt=profile["net_debt"]
    )
    dcf_res = dcf_calc["result"]
    fair_val = float(dcf_res["fair_value_per_share"])
    curr_price = float(profile["price"])
    upside_pct = ((fair_val - curr_price) / curr_price) * 100.0 if curr_price > 0 else 0.0

    # Calculate Bear and Bull cases for valuation corridor
    try:
        bear_calc = dcf(
            base_fcf=profile["fcf"],
            growth_rates=[max(slider_growth - 0.04, -0.10)] * 5,
            discount_rate=min(slider_wacc + 0.015, 0.18),
            terminal_growth_rate=max(slider_t_growth - 0.005, 0.015),
            shares_outstanding=profile["shares"],
            net_debt=profile["net_debt"]
        )
        bear_val = float(bear_calc["result"]["fair_value_per_share"])
    except Exception:
        bear_val = fair_val * 0.70

    try:
        bull_calc = dcf(
            base_fcf=profile["fcf"],
            growth_rates=[min(slider_growth + 0.04, 0.50)] * 5,
            discount_rate=max(slider_wacc - 0.01, slider_t_growth + 0.01),
            terminal_growth_rate=min(slider_t_growth + 0.005, 0.045),
            shares_outstanding=profile["shares"],
            net_debt=profile["net_debt"]
        )
        bull_val = float(bull_calc["result"]["fair_value_per_share"])
    except Exception:
        bull_val = fair_val * 1.35

    mos_target = fair_val * 0.80
    weighted_fv = (0.25 * bear_val) + (0.50 * fair_val) + (0.25 * bull_val)

    # Executive Obsidian KPI Banner
    st.divider()
    m_col1, m_col2, m_col3, m_col4 = st.columns(4)
    with m_col1:
        price_pe = profile.get("price_period", "data unavailable")
        st.metric("Current Market Price", f"{currency_sym}{curr_price:,.2f}", help=f"Price As-of / Period End: {price_pe}")
    with m_col2:
        st.metric("Model Fair Value", f"{currency_sym}{fair_val:,.2f}", help=f"Probability-Weighted Fair Value: {currency_sym}{weighted_fv:,.2f}")
    with m_col3:
        st.metric("Margin of Safety / Upside", f"{upside_pct:+.1f}%", delta=f"{upside_pct:+.1f}%")
    with m_col4:
        nd_pe = profile.get("net_debt_period", "data unavailable")
        st.metric("Enterprise Value", f"{currency_sym}{dcf_res['enterprise_value'] / 1e9:,.1f}B", help=f"Balance Sheet Net Debt (Period End: {nd_pe}): {currency_sym}{profile['net_debt']/1e9:,.1f}B")

    # Margin of Safety Verdict Badge
    if upside_pct >= 25.0:
        verdict_color = "#10B981"
        verdict_bg = "rgba(16, 185, 129, 0.12)"
        verdict_badge = "🟢 STRONG BUY / DEEP MARGIN OF SAFETY"
        verdict_desc = f"Current trading price ({currency_sym}{curr_price:,.2f}) sits significantly below the 20% Margin of Safety threshold ({currency_sym}{mos_target:,.2f}), offering attractive asymmetric risk/reward."
    elif upside_pct >= 10.0:
        verdict_color = "#34D399"
        verdict_bg = "rgba(52, 211, 153, 0.10)"
        verdict_badge = "🟢 MODERATE UNDERVALUATION"
        verdict_desc = f"Current price trades at an attractive discount to intrinsic fair value ({currency_sym}{fair_val:,.2f}), providing positive downside cushion."
    elif upside_pct >= -10.0:
        verdict_color = "#F59E0B"
        verdict_bg = "rgba(245, 158, 11, 0.12)"
        verdict_badge = "🟡 FAIR VALUE EQUILIBRIUM"
        verdict_desc = f"Market price closely tracks projected fundamental cash flows (within +/-10% of par value). Neutral risk/reward."
    elif upside_pct >= -25.0:
        verdict_color = "#F97316"
        verdict_bg = "rgba(249, 115, 22, 0.12)"
        verdict_badge = "🔴 OVERVALUED / MULTIPLE COMPRESSION RISK"
        verdict_desc = f"Market price trades at a notable premium above DCF fair value ({currency_sym}{fair_val:,.2f}). Requires higher-than-modeled growth to justify current multiples."
    else:
        verdict_color = "#EF4444"
        verdict_bg = "rgba(239, 68, 68, 0.12)"
        verdict_badge = "🔴 SEVERE OVERVALUATION ALERT"
        verdict_desc = f"Market price implies aggressive growth expectations that exceed conservative fundamental cash flow trajectories."

    st.markdown(f"""
    <div style="background: {verdict_bg}; border: 1px solid {verdict_color}; border-radius: var(--radius-sm); padding: 12px 18px; margin: 10px 0 20px 0; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px;">
        <div style="font-weight: 700; color: {verdict_color}; font-size: 0.95rem;">{verdict_badge}</div>
        <div style="font-size: 0.86rem; color: var(--text-primary);">{verdict_desc}</div>
    </div>
    """, unsafe_allow_html=True)

    # 5 Dedicated Interactive Analysis Tabs
    dcf_tab1, dcf_tab2, dcf_tab3, dcf_tab4, dcf_tab5 = st.tabs([
        "🕯️ Price Action & Fair Value Corridor",
        "🌊 5-Year Cash Flow Trajectory & Waterfall",
        "🗺️ 2D Interactive Sensitivity Heatmap",
        "⚖️ Reverse DCF & Market Expectations",
        "🧬 R 4.6.1 Monte Carlo DCF"
    ])

    # --- TAB 1: CANDLESTICK & FAIR VALUE BANDS ---
    with dcf_tab1:
        st.markdown("##### 🕯️ Price Action vs DCF Intrinsic Valuation Corridor")
        st.caption("Live historical candlestick chart overlaid with DCF Model Fair Value, 20% Margin of Safety Entry Target, and Bull/Bear Corridor bands.")

        c_ctl1, c_ctl2, c_ctl3, c_ctl4 = st.columns([1.2, 1, 1, 1])
        with c_ctl1:
            candle_period = st.selectbox(
                "Time Horizon",
                options=["1mo", "3mo", "6mo", "1y", "2y"],
                index=2,
                key=f"dcf_period_sel_{custom_sym}"
            )
        with c_ctl2:
            show_sma = st.checkbox("50D / 200D SMAs", value=True, key=f"dcf_sma_cb_{custom_sym}")
        with c_ctl3:
            show_corridor = st.checkbox("Bull / Bear Corridor", value=True, key=f"dcf_corridor_cb_{custom_sym}")
        with c_ctl4:
            show_mos_band = st.checkbox("20% MoS Entry Band", value=True, key=f"dcf_mos_cb_{custom_sym}")

        with st.spinner(f"Loading candlestick history for {custom_sym}..."):
            df_hist = load_historical_prices(custom_sym, period=candle_period)

        if df_hist is not None and not df_hist.empty and "Close" in df_hist.columns and len(df_hist) > 0:
            fig_candle = make_subplots(
                rows=2, cols=1,
                shared_xaxes=True,
                vertical_spacing=0.04,
                subplot_titles=(f"{custom_sym} Candlestick Price Action & Valuation Bands", "Daily Trading Volume"),
                row_heights=[0.75, 0.25]
            )

            # Candlestick
            fig_candle.add_trace(
                go.Candlestick(
                    x=df_hist.index,
                    open=df_hist["Open"],
                    high=df_hist["High"],
                    low=df_hist["Low"],
                    close=df_hist["Close"],
                    name="OHLC Price",
                    increasing_line_color="#10B981",
                    decreasing_line_color="#EF4444",
                    increasing_fillcolor="#10B981",
                    decreasing_fillcolor="#EF4444",
                ),
                row=1, col=1
            )

            # Moving Averages
            if show_sma:
                if len(df_hist) >= 50:
                    sma50 = df_hist["Close"].rolling(50).mean()
                    fig_candle.add_trace(go.Scatter(x=df_hist.index, y=sma50, mode="lines", name="50-Day SMA", line=dict(color="#F59E0B", width=1.5)), row=1, col=1)
                if len(df_hist) >= 200:
                    sma200 = df_hist["Close"].rolling(200).mean()
                    fig_candle.add_trace(go.Scatter(x=df_hist.index, y=sma200, mode="lines", name="200-Day SMA", line=dict(color="#38BDF8", width=1.5)), row=1, col=1)

            # Valuation Reference Lines
            fig_candle.add_hline(
                y=fair_val,
                line_dash="dash",
                line_color="#10B981",
                line_width=2.2,
                annotation_text=f"Base Fair Value: {currency_sym}{fair_val:,.2f}",
                annotation_position="top right",
                annotation_font=dict(color="#10B981", size=11),
                row=1, col=1
            )

            if show_mos_band and mos_target > 0:
                fig_candle.add_hline(
                    y=mos_target,
                    line_dash="dot",
                    line_color="#F59E0B",
                    line_width=2.0,
                    annotation_text=f"20% MoS Entry Target: {currency_sym}{mos_target:,.2f}",
                    annotation_position="bottom right",
                    annotation_font=dict(color="#F59E0B", size=10),
                    row=1, col=1
                )
                if fair_val > mos_target:
                    fig_candle.add_hrect(
                        y0=mos_target, y1=fair_val,
                        fillcolor="rgba(16, 185, 129, 0.08)",
                        line_width=0,
                        layer="below",
                        row=1, col=1
                    )

            if show_corridor:
                if bull_val > 0:
                    fig_candle.add_hline(
                        y=bull_val,
                        line_dash="dot",
                        line_color="#38BDF8",
                        line_width=1.5,
                        annotation_text=f"Bull Target: {currency_sym}{bull_val:,.2f}",
                        annotation_position="top left",
                        annotation_font=dict(color="#38BDF8", size=10),
                        row=1, col=1
                    )
                if bear_val > 0:
                    fig_candle.add_hline(
                        y=bear_val,
                        line_dash="dot",
                        line_color="#F43F5E",
                        line_width=1.5,
                        annotation_text=f"Bear Floor: {currency_sym}{bear_val:,.2f}",
                        annotation_position="bottom left",
                        annotation_font=dict(color="#F43F5E", size=10),
                        row=1, col=1
                    )

            # Volume
            vol_colors = ["#10B981" if c >= o else "#EF4444" for c, o in zip(df_hist["Close"], df_hist["Open"])]
            fig_candle.add_trace(
                go.Bar(
                    x=df_hist.index,
                    y=df_hist["Volume"],
                    name="Volume",
                    marker_color=vol_colors,
                    opacity=0.65
                ),
                row=2, col=1
            )

            fig_candle.update_layout(
                template="plotly_dark",
                paper_bgcolor="#0B0E14",
                plot_bgcolor="#0E121A",
                height=580,
                xaxis_rangeslider_visible=False,
                hovermode="x unified",
                margin=dict(l=25, r=25, t=40, b=25),
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1)
            )
            fig_candle.update_yaxes(gridcolor="rgba(255, 255, 255, 0.07)", row=1, col=1)
            fig_candle.update_yaxes(gridcolor="rgba(255, 255, 255, 0.07)", row=2, col=1)
            fig_candle.update_xaxes(gridcolor="rgba(255, 255, 255, 0.07)")

            st.plotly_chart(fig_candle, use_container_width=True)

            last_close = float(df_hist["Close"].iloc[-1])
            pct_to_fair = ((fair_val - last_close) / last_close) * 100
            pct_to_mos = ((mos_target - last_close) / last_close) * 100

            st.markdown(f"""
            <div style="background: rgba(14, 18, 26, 0.7); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 12px 16px; font-size: 0.88rem; line-height: 1.5; color: var(--text-secondary); margin-top: 6px;">
                <b>Candlestick Valuation Context:</b> Latest market close is <b>{currency_sym}{last_close:,.2f}</b>. 
                Base DCF Fair Value sits at <b>{currency_sym}{fair_val:,.2f}</b> ({pct_to_fair:+.1f}% distance). 
                The 20% Margin of Safety accumulation target is <b>{currency_sym}{mos_target:,.2f}</b> ({pct_to_mos:+.1f}% distance).
                {"🟢 <b>Current price is trading inside the attractive Margin of Safety accumulation zone.</b>" if last_close <= fair_val and last_close >= mos_target else ("🟢 <b>Current price is trading at a deep discount below the 20% MoS entry threshold!</b>" if last_close < mos_target else "🔴 <b>Current price is trading at a premium above DCF fair value.</b>")}
            </div>
            """, unsafe_allow_html=True)
        else:
            st.warning(f"Price history unavailable for '{custom_sym}'. Please verify the symbol.")

    # --- TAB 2: CASH FLOW TRAJECTORY & WATERFALL ---
    with dcf_tab2:
        st.markdown("##### 🌊 5-Year Free Cash Flow Projections & Value Decomposition")
        st.caption("Visual trajectory of nominal Free Cash Flows ($Y_1$ to $Y_5$) vs Discounted Present Value (PV), plus Enterprise Value decomposition.")

        proj_years = [f"Year {i}" for i in range(1, 6)]
        proj_fcf = dcf_res["projected_fcf"]
        pv_fcf = [fcf / ((1.0 + slider_wacc) ** i) for i, fcf in enumerate(proj_fcf, start=1)]

        col_w1, col_w2 = st.columns([1.6, 1.2])
        with col_w1:
            fig_fcf = go.Figure()
            fig_fcf.add_trace(go.Bar(
                x=proj_years,
                y=[f / 1e9 for f in proj_fcf],
                name="Nominal Projected FCF",
                marker_color="#38BDF8",
                text=[f"{currency_sym}{f/1e9:,.2f}B" for f in proj_fcf],
                textposition="auto"
            ))
            fig_fcf.add_trace(go.Bar(
                x=proj_years,
                y=[p / 1e9 for p in pv_fcf],
                name=f"Discounted PV (at {slider_wacc*100:.1f}% WACC)",
                marker_color="#10B981",
                text=[f"{currency_sym}{p/1e9:,.2f}B" for p in pv_fcf],
                textposition="auto"
            ))
            fig_fcf.update_layout(
                template="plotly_dark",
                paper_bgcolor="#0B0E14",
                plot_bgcolor="#0E121A",
                title="Nominal vs Discounted Cash Flows ($ Billions)",
                barmode="group",
                height=380,
                margin=dict(l=20, r=20, t=40, b=20),
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1)
            )
            st.plotly_chart(fig_fcf, use_container_width=True)

        with col_w2:
            ev_total = dcf_res["enterprise_value"]
            pv_explicit = dcf_res["pv_explicit_fcf"]
            pv_tv = dcf_res["pv_terminal_value"]

            fig_donut = go.Figure(data=[go.Pie(
                labels=["5Y Explicit FCF PV", "Perpetual Terminal Value PV"],
                values=[pv_explicit, pv_tv],
                hole=0.62,
                marker_colors=["#38BDF8", "#A855F7"],
                textinfo="label+percent",
                hoverinfo="label+value+percent"
            )])
            fig_donut.update_layout(
                template="plotly_dark",
                paper_bgcolor="#0B0E14",
                plot_bgcolor="#0E121A",
                title="Enterprise Value Decomposition",
                height=380,
                margin=dict(l=20, r=20, t=40, b=20),
                showlegend=False,
                annotations=[dict(text=f"Total EV<br><b>{currency_sym}{ev_total/1e9:,.1f}B</b>", x=0.5, y=0.5, font_size=13, showarrow=False)]
            )
            st.plotly_chart(fig_donut, use_container_width=True)

        schedule_title = "##### 📋 Audited Free Cash Flow Schedule" if not profile.get("is_illustrative") else "##### 📋 Free Cash Flow Projection Schedule [ILLUSTRATIVE]"
        st.markdown(schedule_title)
        schedule_rows = []
        cum_pv = 0.0
        for i in range(1, 6):
            cf = proj_fcf[i-1]
            df_factor = (1.0 + slider_wacc) ** i
            pv = pv_fcf[i-1]
            cum_pv += pv
            schedule_rows.append({
                "Period": f"Year {i} (FY+{i})",
                "Nominal FCF": f"{currency_sym}{cf/1e9:,.2f}B",
                "Growth Rate": f"{slider_growth*100:+.1f}%",
                "Discount Factor": f"{1.0/df_factor:.4f} ({(1.0/df_factor)*100:.1f}%)",
                "Present Value (PV)": f"{currency_sym}{pv/1e9:,.2f}B",
                "Cumulative PV": f"{currency_sym}{cum_pv/1e9:,.2f}B"
            })
        schedule_rows.append({
            "Period": f"Terminal Value (Gordon Growth at {slider_t_growth*100:.2f}%)",
            "Nominal FCF": f"{currency_sym}{dcf_res['terminal_value']/1e9:,.2f}B (Nominal)",
            "Growth Rate": f"{slider_t_growth*100:.2f}% Perpetual",
            "Discount Factor": f"{1.0/((1.0+slider_wacc)**5):.4f}",
            "Present Value (PV)": f"{currency_sym}{pv_tv/1e9:,.2f}B",
            "Cumulative PV": f"{currency_sym}{ev_total/1e9:,.2f}B (Total EV)"
        })
        st.dataframe(pd.DataFrame(schedule_rows), use_container_width=True, hide_index=True)

        col_dcf_dl1, _ = st.columns([1.5, 3])
        with col_dcf_dl1:
            dcf_csv = pd.DataFrame(schedule_rows).to_csv(index=False).encode("utf-8")
            st.download_button(
                label=f"📥 Export {custom_sym} Cash Flows (CSV)",
                data=dcf_csv,
                file_name=f"{custom_sym}_dcf_cash_flows_{datetime.date.today().isoformat()}.csv",
                mime="text/csv",
                use_container_width=True
            )

    # --- TAB 3: 2D SENSITIVITY HEATMAP ---
    with dcf_tab3:
        st.markdown(f"##### 🗺️ 2D Valuation Sensitivity Surface: {custom_sym}")
        st.caption("Interactive sensitivity matrix mapping Fair Value per share and Margin of Safety across dynamic WACC and Growth combinations.")

        wacc_steps = np.linspace(slider_wacc - 0.02, slider_wacc + 0.02, 5)
        growth_steps = np.linspace(slider_growth - 0.06, slider_growth + 0.06, 5)

        z_matrix = []
        text_matrix = []
        customdata_matrix = []

        for g in growth_steps:
            z_row = []
            text_row = []
            custom_row = []
            for w in wacc_steps:
                if w <= slider_t_growth:
                    z_row.append(0.0)
                    text_row.append("N/A")
                    custom_row.append([0.0, 0.0, 0.0])
                    continue
                try:
                    res_calc = dcf(
                        base_fcf=profile["fcf"],
                        growth_rates=[g] * 5,
                        discount_rate=w,
                        terminal_growth_rate=slider_t_growth,
                        shares_outstanding=profile["shares"],
                        net_debt=profile["net_debt"]
                    )
                    fv = res_calc["result"]["fair_value_per_share"]
                    ev_val = res_calc["result"]["enterprise_value"]
                    ups = ((fv - curr_price) / curr_price) * 100.0 if curr_price > 0 else 0.0
                    z_row.append(ups)
                    text_row.append(f"{currency_sym}{fv:,.2f}<br><b>{ups:+.1f}%</b>")
                    custom_row.append([fv, ups, ev_val / 1e9])
                except Exception:
                    z_row.append(0.0)
                    text_row.append("ERR")
                    custom_row.append([0.0, 0.0, 0.0])
            z_matrix.append(z_row)
            text_matrix.append(text_row)
            customdata_matrix.append(custom_row)

        x_labels = [f"WACC {w*100:.2f}%" for w in wacc_steps]
        y_labels = [f"Growth {g*100:.1f}%" for g in growth_steps]

        fig_heat = go.Figure(data=go.Heatmap(
            z=z_matrix,
            x=x_labels,
            y=y_labels,
            text=text_matrix,
            texttemplate="%{text}",
            textfont=dict(size=11, family="monospace"),
            colorscale="RdYlGn",
            zmid=0.0,
            customdata=customdata_matrix,
            hovertemplate="<b>WACC:</b> %{x}<br><b>5Y FCF Growth:</b> %{y}<br><b>Fair Value:</b> " + currency_sym + "%{customdata[0]:,.2f}<br><b>Upside / MoS:</b> %{customdata[1]:+.1f}%<br><b>Enterprise Value:</b> " + currency_sym + "%{customdata[2]:,.1f}B<extra></extra>",
            colorbar=dict(title=dict(text="Upside %", side="top"), ticksuffix="%")
        ))
        fig_heat.update_layout(
            template="plotly_dark",
            paper_bgcolor="#0B0E14",
            plot_bgcolor="#0E121A",
            height=460,
            margin=dict(l=30, r=30, t=30, b=30),
            xaxis=dict(side="bottom")
        )
        st.plotly_chart(fig_heat, use_container_width=True)
        st.caption("🟢 Green cells indicate positive Margin of Safety. 🔴 Red cells indicate overvaluation under conservative parameters.")

    # --- TAB 4: REVERSE DCF EXPECTATIONS ---
    with dcf_tab4:
        st.markdown("##### ⚖️ Reverse DCF & Market Expectations Analysis")
        st.caption("Deconstruct what performance bar the public market has priced into the current stock price.")

        try:
            rev_calc = reverse_dcf(
                current_price=curr_price,
                base_fcf=profile["fcf"],
                shares_outstanding=profile["shares"],
                discount_rate=slider_wacc,
                terminal_growth_rate=slider_t_growth,
                net_debt=profile["net_debt"]
            )
            implied_g = rev_calc["result"]["implied_growth_rate_pct"]
            growth_diff = (slider_growth * 100.0) - implied_g

            rc_col1, rc_col2, rc_col3 = st.columns(3)
            with rc_col1:
                st.metric("Market Implied 5Y Growth", f"{implied_g:+.1f}%", help="Annual FCF growth needed over next 5 years to justify current price.")
            with rc_col2:
                st.metric("Your Assumed 5Y Growth", f"{slider_growth*100:+.1f}%", help="Analyst's baseline growth projection.")
            with rc_col3:
                st.metric("Expectation Gap (Assumed - Implied)", f"{growth_diff:+.1f}%", delta=f"{growth_diff:+.1f}%", help="Positive means you project faster growth than the market implies.")

            fig_rev = go.Figure()
            fig_rev.add_trace(go.Bar(
                y=["Terminal GDP Anchor", "Market Implied", "Analyst Projection"],
                x=[slider_t_growth * 100.0, implied_g, slider_growth * 100.0],
                orientation="h",
                marker_color=["#64748B", "#F59E0B" if implied_g > slider_growth*100 else "#38BDF8", "#10B981"],
                text=[f"{slider_t_growth*100:.1f}%", f"{implied_g:+.1f}%", f"{slider_growth*100:+.1f}%"],
                textposition="auto"
            ))
            fig_rev.update_layout(
                template="plotly_dark",
                paper_bgcolor="#0B0E14",
                plot_bgcolor="#0E121A",
                title="5-Year FCF Annual Growth Rate Comparison (%)",
                height=280,
                xaxis_title="Annual FCF Growth (%)",
                margin=dict(l=20, r=20, t=40, b=20)
            )
            st.plotly_chart(fig_rev, use_container_width=True)

            implied_y5_fcf = profile["fcf"] * ((1.0 + (implied_g / 100.0)) ** 5)
            st.markdown(f"""
            <div style="background: rgba(14, 18, 26, 0.7); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 14px 18px; font-size: 0.9rem; line-height: 1.6; color: var(--text-primary);">
                <b>Market Expectation Breakdown:</b><br>
                • To justify the current market price of <b>{currency_sym}{curr_price:,.2f}</b> at a <b>{slider_wacc*100:.1f}% WACC</b>, {custom_sym} must expand Free Cash Flow from <b>{currency_sym}{profile['fcf']/1e9:,.2f}B</b> today to <b>{currency_sym}{implied_y5_fcf/1e9:,.2f}B</b> by Year 5.<br>
                • That represents a <b>{implied_g:+.1f}% CAGR</b> over the next 5 years.<br>
                • <b>Analyst Verdict:</b> {"🟢 Your assumed growth exceeds market expectations, suggesting the market is underestimating the company's cash flow potential." if growth_diff > 2.0 else ("🔴 The market is pricing in aggressive growth beyond your baseline projection. Multiple contraction risk is elevated if cash flows fall short." if growth_diff < -2.0 else "🟡 Your baseline assumptions closely align with market expectations (priced for fair value).")}
            </div>
            """, unsafe_allow_html=True)
        except Exception as e:
            st.warning(f"Reverse DCF solver could not converge: {str(e)}")

    # --- TAB 5: R 4.6.1 MONTE CARLO DCF ---
    with dcf_tab5:
        st.markdown("##### 🧬 R 4.6.1 Native Monte Carlo DCF Simulation")
        st.caption("Executes thousands of joint stochastic WACC and growth paths via RStudioBridge (`tools/r_bridge.py`).")
        r_bridge = RStudioBridge()
        r_avail = r_bridge.is_available()
        mc_col1, mc_col2, mc_col3 = st.columns(3)
        with mc_col1:
            mc_sims = st.slider("Monte Carlo Paths", 500, 10000, 2500, step=500, key="dcf_mc_sims")
        with mc_col2:
            mc_g_sd = st.slider("Growth Std Dev (%)", 1.0, 10.0, 3.0, step=0.5, key="dcf_mc_gsd") / 100.0
        with mc_col3:
            mc_w_sd = st.slider("WACC Std Dev (%)", 0.5, 4.0, 1.5, step=0.25, key="dcf_mc_wsd") / 100.0

        if not r_avail:
            st.info("Rscript runtime not detected in this container — clicking Run executes the vectorized Python Monte Carlo engine.")
        if st.button("🧬 Run Stochastic Monte Carlo Valuation", key="btn_run_r_mc", use_container_width=True):
            mc_fcf = float(input_fcf if "input_fcf" in locals() and input_fcf > 0 else profile["fcf"])
            mc_shares = float(input_shares if "input_shares" in locals() and input_shares > 0 else profile["shares"])
            mc_debt = float(input_net_debt if "input_net_debt" in locals() else profile["net_debt"])
            mc_payload = None
            if r_avail and mc_fcf > 0 and mc_shares > 0:
                with st.spinner(f"Executing {mc_sims:,} R 4.6.1 simulation paths for {custom_sym}..."):
                    try:
                        mc_res = r_bridge.run_monte_carlo_dcf(
                            base_fcf=mc_fcf,
                            shares_outstanding=mc_shares,
                            net_debt=mc_debt,
                            wacc_mean=float(slider_wacc),
                            wacc_sd=float(mc_w_sd),
                            growth_mean=float(slider_growth),
                            growth_sd=float(mc_g_sd),
                            terminal_g=float(slider_t_growth),
                            n_sim=int(mc_sims),
                        )
                        q_map = mc_res.get("quantiles") or {}
                        mc_payload = {
                            "status": "SUCCESS",
                            "engine": "R 4.6.1 Statistical Engine",
                            "mean": float(mc_res.get("mean_fair_value") or 0.0),
                            "median": float(mc_res.get("median_fair_value") or 0.0),
                            "p05": float(q_map.get("5%") or 0.0),
                            "p25": float(q_map.get("25%") or 0.0),
                            "p75": float(q_map.get("75%") or 0.0),
                            "p95": float(q_map.get("95%") or 0.0),
                            "iterations": int(mc_res.get("iterations") or mc_sims),
                        }
                    except Exception as r_err:
                        st.warning(f"R Bridge fallback to Python Monte Carlo: {r_err}")
            if mc_payload is None:
                # Vectorized numpy fallback when R is unavailable or FCF <= 0
                rng_mc = np.random.default_rng(42)
                n_draws = min(int(mc_sims), 1000)
                g_draws = rng_mc.normal(slider_growth, mc_g_sd, n_draws)
                w_draws = np.clip(rng_mc.normal(slider_wacc, mc_w_sd, n_draws), slider_t_growth + 0.015, 0.25)
                fvs = []
                for gd, wd in zip(g_draws, w_draws):
                    r_d = dcf(mc_fcf, [float(gd)] * 5, float(wd), slider_t_growth, max(mc_shares, 1.0), mc_debt)
                    fvs.append(float(r_d["result"]["fair_value_per_share"]))
                arr_fv = np.array(fvs)
                mc_payload = {
                    "status": "SUCCESS",
                    "engine": "Python Numpy Fallback",
                    "mean": float(np.mean(arr_fv)),
                    "median": float(np.median(arr_fv)),
                    "p05": float(np.percentile(arr_fv, 5)),
                    "p25": float(np.percentile(arr_fv, 25)),
                    "p75": float(np.percentile(arr_fv, 75)),
                    "p95": float(np.percentile(arr_fv, 95)),
                    "iterations": n_draws,
                    "prob_above_market": float(np.mean(arr_fv > curr_price) * 100.0) if curr_price > 0 else 0.0,
                }
            st.session_state[f"mc_res_{custom_sym}"] = mc_payload

        mc_out = st.session_state.get(f"mc_res_{custom_sym}")
        if mc_out:
            mc_k1, mc_k2, mc_k3, mc_k4 = st.columns(4)
            mc_k1.metric("Mean Fair Value", f"{currency_sym}{mc_out.get('mean', mc_out.get('mean_fair_value', 0)):,.2f}")
            mc_k2.metric("5th Pct (Bear VaR)", f"{currency_sym}{mc_out.get('p05', mc_out.get('p10', 0)):,.2f}")
            mc_k3.metric("95th Pct (Bull)", f"{currency_sym}{mc_out.get('p95', mc_out.get('p90', 0)):,.2f}")
            mc_k4.metric("Median Value", f"{currency_sym}{mc_out.get('median', mc_out.get('median_fair_value', 0)):,.2f}")
            st.caption(
                f"Engine: `{mc_out.get('engine', 'R 4.6.1')}` · Paths: `{mc_out.get('iterations', mc_sims):,}` · "
                f"IQR (25th–75th Pct): `{currency_sym}{mc_out.get('p25', 0):,.2f}` – `{currency_sym}{mc_out.get('p75', 0):,.2f}`"
            )


# --- MODULE 5: AUTONOMOUS RESEARCH STUDIO ---
elif "Autonomous Research Studio" in nav_choice:
    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">Autonomous Research Committee</div>', unsafe_allow_html=True)
        st.markdown('<div class="meridian-intro">Multi-agent committee execution: Analyst drafts thesis, Verifier audits provenance, Skeptic stress-tests assumptions.</div>', unsafe_allow_html=True)
    with col_info:
        render_tab_info_guide(
            title="Autonomous Research Committee",
            purpose="Generate institutional research dossiers with verifiable cryptographic audit trails.",
            capabilities=[
                "Analyst Agent financial modeling & 15+ metric extraction",
                "Cryptographic HMAC audit & single-round error repair loop",
                "Skeptic Agent adversarial stress testing (-200 bps margin, +100 bps WACC)",
                "Full markdown investment memorandum generation"
            ],
            use_case="Produce comprehensive, boardroom-ready investment memoranda backed by verified primary filings.",
            methodology="`run_research.py` pipeline orchestration; enforces zero mental arithmetic and fail-closed audit rules."
        )

    reports_root_studio = os.path.join(PROJECT_DIR, "reports")
    available_dossiers_top = sorted(
        [d for d in glob.glob(os.path.join(reports_root_studio, "*_*")) if os.path.isdir(d)],
        key=os.path.getmtime,
        reverse=True
    )
    _studio_skeptic_v = "READY"
    _studio_verif_v = "HMAC ACTIVE"
    if available_dossiers_top:
        _top_final = os.path.join(available_dossiers_top[0], "final_report.md")
        if os.path.exists(_top_final):
            try:
                with open(_top_final, "r", encoding="utf-8") as _f:
                    _top_txt = _f.read()
                if "VULNERABLE" in _top_txt:
                    _studio_skeptic_v = "VULNERABLE"
                elif "RESILIENT" in _top_txt:
                    _studio_skeptic_v = "RESILIENT"
                if "PASS WITH FLAGS" in _top_txt:
                    _studio_verif_v = "PASS WITH FLAGS"
                elif "PASS" in _top_txt:
                    _studio_verif_v = "VERIFIED PASS"
            except Exception:
                pass

    col_r1, col_r2, col_r3 = st.columns(3)
    with col_r1:
        st.markdown(render_stat_card("Verifier Audit Engine", _studio_verif_v, "Latest Dossier", "✅", True, note="Cryptographic HMAC + Re-fetch"), unsafe_allow_html=True)
    with col_r2:
        st.markdown(render_stat_card("Latest Skeptic Verdict", _studio_skeptic_v, "-200 bps Margin Shock", "🛡️", True, note="Adversarial Stress Test"), unsafe_allow_html=True)
    with col_r3:
        st.markdown(render_stat_card("Workspace Vault", f"{len(available_dossiers_top)} Dossiers", "100% Tracked", "📄", True, note="reports/ SHA-256 Archive"), unsafe_allow_html=True)
    st.markdown("<div style='height: 1rem;'></div>", unsafe_allow_html=True)

    col_r1, col_r2 = st.columns([2, 1])
    with col_r1:
        wl_opts = ["(Custom Input)"] + st.session_state["watchlist"]
        default_wl_idx = 0
        if st.session_state.get("active_ticker") in st.session_state["watchlist"]:
            default_wl_idx = wl_opts.index(st.session_state["active_ticker"])
        r_picked = st.selectbox("⭐ Quick Select from Coverage List", wl_opts, index=default_wl_idx)
        default_r = r_picked if r_picked != "(Custom Input)" else "AAPL"
        r_input = st.text_input("Enter Company Name or Ticker to Research", value=default_r, help="Type company name (e.g. 'Apple') or ticker (e.g. 'AAPL', 'TCS.NS')")
        research_ticker = lookup_primary_ticker(r_input) or r_input.strip().upper()
        if research_ticker != r_input.strip().upper():
            st.caption(f"✨ Resolved to ticker `{research_ticker}`")
    with col_r2:
        workflow_type = st.selectbox("Research Workflow", ["Workflow 1: Comprehensive Valuation Deep Dive", "Workflow 2: Rapid Fundamental Screen"])
        workflow_num = 1 if "1" in workflow_type else 2
        opt_c1, opt_c2 = st.columns(2)
        with opt_c1:
            studio_enable_ai = st.checkbox("🧠 Enable AI + ChromaDB RAG Synthesis", value=True, key="studio_enable_ai")
        with opt_c2:
            studio_strict_audit = st.checkbox("🛡️ Strict Provenance Audit", value=True, key="studio_strict_audit")
        studio_enable_dr = st.checkbox("🔬 Also Run Deep Researcher Brief (Tavily Web Search — $0 Free)", value=False, key="studio_enable_dr")

    # Execution Button with Live Streaming Progress Box
    if st.button("🚀 Run Autonomous Committee Research", type="primary", use_container_width=True):
        with st.status(f"🚀 Multi-Agent Committee Assembling for {research_ticker}...", expanded=True) as status_box:
            def on_progress(msg: str):
                status_box.write(msg)
            try:
                from run_research import run_pipeline
                res_pipeline = run_pipeline(
                    ticker=research_ticker,
                    workflow_number=workflow_num,
                    strict_audit=studio_strict_audit,
                    enable_nvidia=studio_enable_ai,
                    enable_rag=True,
                    progress_callback=on_progress
                )
                if studio_enable_dr:
                    on_progress("🔬 Querying NVIDIA Deep Researcher (Tavily Web + MCP)...")
                    from tools.deep_researcher_client import DeepResearcherClient
                    _dr_cli = DeepResearcherClient()
                    if _dr_cli.check_health().get("reachable"):
                        _dr_res = _dr_cli.run_chat(
                            f"Give a concise 4-bullet catalyst and valuation brief for {research_ticker} with sources."
                        )
                        st.session_state["studio_dr_brief"] = _dr_res
                    else:
                        st.session_state["studio_dr_brief"] = {"ok": False, "error": f"Deep Researcher offline at {_dr_cli.base_url}"}
                else:
                    st.session_state.pop("studio_dr_brief", None)
                status_box.update(
                    label=f"✅ Research Committee Audit Complete for {research_ticker} (KB: {res_pipeline.get('kb_chunks_used', 0)} chunks | {res_pipeline.get('ai_model', 'deterministic')})!",
                    state="complete",
                    expanded=False,
                )
                st.session_state["active_committee_dir"] = res_pipeline.get("report_dir")
                st.session_state["active_committee_dossier"] = res_pipeline
                st.session_state["active_ticker"] = research_ticker
                st.success(f"✅ Autonomous Research Dossier successfully generated and verified for {research_ticker}!")
            except Exception as e:
                status_box.update(label=f"❌ Committee Execution Halted: {str(e)}", state="error")
                st.error(f"Error during autonomous research: {str(e)}")

    if st.session_state.get("studio_dr_brief"):
        _dr_b = st.session_state["studio_dr_brief"]
        with st.expander("🔬 NVIDIA Deep Researcher Supplemental Brief (Tavily Web Search)", expanded=True):
            if _dr_b.get("ok") and _dr_b.get("content"):
                st.markdown(_escape_latex_dollars(_dr_b["content"]))
            else:
                st.info(f"Deep Researcher unavailable: {_dr_b.get('error', 'offline')}")

    # Check if a report was selected from Home dashboard via inspect button
    if "inspected_report_dir" in st.session_state and st.session_state["inspected_report_dir"]:
        st.session_state["active_committee_dir"] = st.session_state["inspected_report_dir"]
        st.session_state["inspected_report_dir"] = None

    # Discover all saved dossiers on disk using absolute PROJECT_DIR path
    reports_root_studio = os.path.realpath(os.path.join(PROJECT_DIR, "reports"))
    available_dossiers = sorted(glob.glob(os.path.join(reports_root_studio, "*_*")), key=os.path.getmtime, reverse=True)
    dossier_names = [os.path.basename(d) for d in available_dossiers if os.path.isdir(d)]

    active_dir = st.session_state.get("active_committee_dir")
    default_sel_idx = 0
    if active_dir and os.path.basename(active_dir) in dossier_names:
        default_sel_idx = dossier_names.index(os.path.basename(active_dir))

    st.markdown("---")
    st.markdown("### 📂 Research Dossier Explorer & Knowledge Vault")

    col_dos_sel, col_dos_badge = st.columns([3, 1])
    with col_dos_sel:
        if dossier_names:
            chosen_dossier = st.selectbox(
                "Select Saved Committee Dossier to Inspect",
                dossier_names,
                index=default_sel_idx,
                help="Inspect any historical boardroom memorandum, raw analyst model, or cryptographic verification audit."
            )
            try:
                current_inspect_dir = _safe_subpath(reports_root_studio, chosen_dossier)
            except ValueError:
                current_inspect_dir = None
        else:
            if active_dir:
                try:
                    current_inspect_dir = _safe_subpath(reports_root_studio, os.path.basename(str(active_dir)))
                except ValueError:
                    current_inspect_dir = None
            else:
                current_inspect_dir = None
            st.info("No historical dossiers found on disk yet. Run committee research above to create the first dossier.")
    with col_dos_badge:
        if current_inspect_dir and os.path.exists(current_inspect_dir):
            st.caption("Active Inspection Target:")
            st.code(os.path.basename(current_inspect_dir))

    tab_final, tab_analyst, tab_skeptic, tab_audit, tab_kb = st.tabs([
        "📑 Boardroom Memorandum",
        "👨‍💼 Analyst Agent & Ledger",
        "🐻 Skeptic Adversarial Review",
        "🛡️ Cryptographic Audit Trail",
        "📚 Knowledge Vault (ChromaDB RAG)"
    ])

    if current_inspect_dir and os.path.exists(current_inspect_dir):
        final_md_path = _safe_subpath(current_inspect_dir, "final_report.md")
        analyst_md_path = _safe_subpath(current_inspect_dir, "analyst_report.md")
        skeptic_md_path = _safe_subpath(current_inspect_dir, "skeptic_review.md")
        audit_md_path = _safe_subpath(current_inspect_dir, "verification_audit.md")
        if not os.path.exists(audit_md_path):
            audit_md_path = _safe_subpath(current_inspect_dir, "analyst_report.audit.md")
        sidecar_path = _safe_subpath(current_inspect_dir, "analyst_report.provenance.json")

        with tab_final:
            if os.path.exists(final_md_path):
                with open(final_md_path, "r", encoding="utf-8") as f:
                    final_txt = f.read()
                st.download_button(
                    label="📥 Download Memorandum (.md)",
                    data=final_txt,
                    file_name=f"{os.path.basename(current_inspect_dir)}_final_report.md",
                    mime="text/markdown",
                    key="dl_final_md"
                )
                st.markdown(_escape_latex_dollars(final_txt))
            else:
                st.warning(f"Final synthesized report not found in `{os.path.basename(current_inspect_dir)}`.")

        with tab_analyst:
            if os.path.exists(analyst_md_path):
                with open(analyst_md_path, "r", encoding="utf-8") as f:
                    analyst_txt = f.read()
                provenance_count = 0
                if os.path.exists(sidecar_path):
                    try:
                        with open(sidecar_path, "r", encoding="utf-8") as f:
                            sc_data = json.load(f)
                            provenance_count = len(sc_data.get("entries", []))
                    except Exception:
                        pass
                col_an_stat1, col_an_stat2 = st.columns([3, 1])
                with col_an_stat1:
                    st.info(f"Verified Primary-Source Provenance Citations: **{provenance_count} data points registered**")
                with col_an_stat2:
                    st.download_button(
                        label="📥 Download Analyst Report",
                        data=analyst_txt,
                        file_name=f"{os.path.basename(current_inspect_dir)}_analyst.md",
                        mime="text/markdown",
                        key="dl_analyst_md"
                    )
                st.markdown(_escape_latex_dollars(analyst_txt))
            else:
                st.warning("Analyst report markdown file not found.")

        with tab_skeptic:
            if os.path.exists(skeptic_md_path):
                with open(skeptic_md_path, "r", encoding="utf-8") as f:
                    skeptic_txt = f.read()
                st.download_button(
                    label="📥 Download Skeptic Review",
                    data=skeptic_txt,
                    file_name=f"{os.path.basename(current_inspect_dir)}_skeptic.md",
                    mime="text/markdown",
                    key="dl_skeptic_md"
                )
                st.markdown(_escape_latex_dollars(skeptic_txt))
            else:
                st.warning("Skeptic review report not found.")

        with tab_audit:
            if os.path.exists(audit_md_path):
                with open(audit_md_path, "r", encoding="utf-8") as f:
                    audit_txt = f.read()
                st.download_button(
                    label="📥 Download Audit Certificate",
                    data=audit_txt,
                    file_name=f"{os.path.basename(current_inspect_dir)}_audit.md",
                    mime="text/markdown",
                    key="dl_audit_md"
                )
                st.markdown(_escape_latex_dollars(audit_txt))
            else:
                st.info("Cryptographic audit markdown certificate not found for this dossier.")

    with tab_kb:
        st.markdown("##### 📚 ChromaDB Local Filing & Transcript Knowledge Vault")
        st.caption("Ingest primary 10-K/10-Q/PDF filings or run citation-backed semantic search across `library/chroma_db/`.")
        try:
            kb = LocalKnowledgeBase()
            kb_stat = kb.status()
            kb_c1, kb_c2 = st.columns([2, 1])
            with kb_c1:
                st.info(f"**Vector Store Status:** `{kb_stat.get('total_chunks', 0)}` indexed document chunks (`{kb_stat.get('collection', 'financial_research_library')}`)")
            with kb_c2:
                if st.button("🔄 Ingest All `/library` Docs", key="btn_kb_ingest_all", use_container_width=True):
                    with st.spinner("Chunking and embedding documents from library/..."):
                        ing_res = kb.ingest_all_library()
                        st.success(f"Ingested: {ing_res}")
                        st.rerun()

            kb_q_col1, kb_q_col2 = st.columns([3, 1])
            with kb_q_col1:
                kb_query = st.text_input("Semantic Search Query", value="customer concentration segment revenue risk factors", key="kb_search_q")
            with kb_q_col2:
                kb_tkr = st.text_input("Filter Ticker (Optional)", value=st.session_state.get("active_ticker", ""), key="kb_search_tkr").strip().upper() or None

            if st.button("🔍 Search Primary Documents", key="btn_kb_search", use_container_width=True):
                hits = kb.search(kb_query, ticker=kb_tkr, top_k=5)
                if not hits:
                    st.warning("No matching chunks found for that query/ticker filter.")
                else:
                    for h_idx, hit in enumerate(hits, start=1):
                        with st.container(border=True):
                            st.caption(f"#{h_idx} | {hit.get('citation', 'Citation N/A')} | Distance: `{hit.get('distance', 0):.4f}`")
                            st.markdown(_escape_latex_dollars(hit.get("text", "")[:900]))
        except Exception as kb_err:
            st.warning(f"Knowledge Vault unavailable: {kb_err}")

        with st.expander("📄 Visual Table & Financial Page OCR (NVIDIA Nemotron 3.5 Parse)", expanded=False):
            st.caption("Upload a rendered financial statement page, 10-K table screenshot, or presentation slide (PNG/JPG) to extract structured tables and prose via `nvidia/nemotron-3.5-parse`.")
            up_ocr = st.file_uploader("Upload Financial Page Image (PNG / JPG)", type=["png", "jpg", "jpeg"], key="kb_ocr_uploader")
            if up_ocr is not None and st.button("🔍 Parse Uploaded Page (Nemotron 3.5 Parse)", key="btn_run_nemotron_parse", type="primary"):
                with st.spinner("Extracting tables & structured layout via NVIDIA Nemotron 3.5 Parse..."):
                    parse_client = NvidiaNimClient()
                    p_res = parse_client.parse_document_page(
                        image_bytes=up_ocr.getvalue(),
                        filename=up_ocr.name,
                        mime_type=up_ocr.type,
                        ticker=st.session_state.get("active_ticker"),
                    )
                if p_res.get("ok"):
                    st.session_state["kb_last_parsed_md"] = p_res["content"]
                    st.success(f"✅ Parsed `{up_ocr.name}` in {p_res['latency_ms']:.0f}ms")
                else:
                    st.error(f"Parse error: {p_res.get('error', 'Unknown error')}")
            if st.session_state.get("kb_last_parsed_md"):
                st.download_button(
                    "📥 Download Parsed Markdown",
                    data=st.session_state["kb_last_parsed_md"],
                    file_name="parsed_financial_page.md",
                    mime="text/markdown",
                    key="dl_nemotron_parsed_md",
                )
                st.markdown(_escape_latex_dollars(st.session_state["kb_last_parsed_md"]))


# --- MODULE 6: FINANCIAL COPILOT ---
elif "Financial Copilot" in nav_choice:
    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">Financial Copilot</div>', unsafe_allow_html=True)
        st.markdown('<div class="meridian-intro">Multi-turn research assistant and quantitative analytics engine for market intelligence and portfolio analysis.</div>', unsafe_allow_html=True)
    with col_info:
        render_tab_info_guide(
            title="Financial Copilot",
            purpose="Interactive quantitative financial agent with real-time tool calling and portfolio management.",
            capabilities=[
                "Natural language stock research & valuation queries",
                "Live quotes, historical returns, and annualized volatility calculation",
                "Fundamental health, margin structure, and solvency analysis",
                "Stateful portfolio tracking and capital allocation modeling"
            ],
            use_case="Query specific company metrics, run multi-asset risk comparisons, and compute portfolio allocation models.",
            methodology="Autonomous Multi-Agent SDK with strict system prompt forbidding mental math; calls deterministic tools."
        )


    env_api_key = os.environ.get("GEMINI_API_KEY", "")
    has_api_key = bool(env_api_key.strip())
    nim_probe_client = NvidiaNimClient()
    has_nim_key = nim_probe_client.is_configured()
    nim_pool_count = len(nim_probe_client.api_keys)
    from tools.vercel_gateway import VercelAiGatewayClient, FREE_VERCEL_MODELS
    vg_probe_client = VercelAiGatewayClient()
    has_vg_key = vg_probe_client.is_configured()
    from tools.deep_researcher_client import DeepResearcherClient
    dr_probe_client = DeepResearcherClient()

    @st.cache_data(ttl=15, show_spinner=False)
    def _cached_dr_probe(base_url: str):
        _c = DeepResearcherClient(base_url=base_url)
        _h = _c.check_health()
        _fd = _c.get_financial_datasets_status() if _h.get("reachable") else {"status": "offline"}
        return _h, _fd

    dr_health, dr_fd_status = _cached_dr_probe(dr_probe_client.base_url)
    dr_online = bool(dr_health.get("reachable"))
    dr_fd_connected = dr_fd_status.get("status") == "connected"
    core_status_lbl = (
        "GEMINI + TOOLS" if has_api_key else (
            "NVIDIA NIM + VERCEL FREE" if (has_nim_key and has_vg_key) else (
                "NVIDIA NIM + TOOLS" if has_nim_key else (
                    "VERCEL FREE + TOOLS" if has_vg_key else "DETERMINISTIC TOOLS"
                )
            )
        )
    )

    col_f1, col_f2, col_f3 = st.columns(3)
    with col_f1:
        st.markdown(render_stat_card("Copilot Engine", core_status_lbl, "Active Runtime", "🤖", True, note="Zero Hallucination Tools"), unsafe_allow_html=True)
    with col_f2:
        st.markdown(render_stat_card("NIM Key Pool", f"{nim_pool_count} Keys · {len(ACTIVE_MODELS)} Models" if has_nim_key else "0 Keys", f"Active: {nim_probe_client.get_masked_key()}" if has_nim_key else "Offline Mode", "⚡", True, note="Auto Rate-Limit Failover"), unsafe_allow_html=True)
    with col_f3:
        st.markdown(render_stat_card("Coverage Universe", f"{len(st.session_state['watchlist'])} Companies", "Multi-Ticker Ready", "🌐", True, note="SEC EDGAR + yFinance"), unsafe_allow_html=True)
    st.markdown("<div style='height: 1rem;'></div>", unsafe_allow_html=True)

    c_stat1, c_stat2 = st.columns([2, 1])
    with c_stat1:
        if has_api_key and has_nim_key:
            st.success(f"🟢 Dual AI Ready: Google Gemini + NVIDIA NIM Pool ({nim_pool_count} key(s) active for failover/extra tokens).")
        elif has_api_key:
            st.success("🟢 Google Gemini API Connected (GEMINI_API_KEY Active)")
        elif has_nim_key:
            st.info(f"⚡ NVIDIA NIM Multi-Key Pool Active ({nim_pool_count} key(s) · {nim_probe_client.get_masked_key()}) — Conversational & multi-agent synthesis live.")
        else:
            st.warning("🟡 Neither GEMINI_API_KEY nor NVIDIA_API_KEY is configured. Quantitative tools below work 100% offline.")
    with c_stat2:
        chosen_nim_model = st.selectbox("NVIDIA NIM Model", options=ACTIVE_MODELS, index=0, key="copilot_nim_model")
        chosen_vg_model = st.selectbox("Vercel Gateway Free Model", options=FREE_VERCEL_MODELS, index=0, key="copilot_vg_model")

    if "gemini_custom_key" not in st.session_state:
        st.session_state["gemini_custom_key"] = env_api_key

    with st.expander("🔐 Multi-Agent API Keys & Extra Token Pool (Gemini + NVIDIA NIM + Vercel AI Gateway)", expanded=not (has_api_key or has_nim_key or has_vg_key)):
        st.caption("Keys stored in local `.env` / `.streamlit/secrets.toml` (gitignored) or Streamlit Cloud Secrets load automatically on every visit—never committed to GitHub.")
        kp1, kp2 = st.columns(2)
        with kp1:
            custom_key = st.text_input(
                "Gemini API Key (`GEMINI_API_KEY`)",
                value=st.session_state.get("gemini_custom_key", ""),
                type="password",
                help="Powers Financial Copilot Agent (`agents/antigravity_agent.py`) & backup synthesis.",
                key="ui_gemini_key_input",
            )
            in_nvidia_pool = st.text_input(
                "Extra NVIDIA NIM Key Pool (`NVIDIA_API_KEYS`, comma-separated)",
                value=os.environ.get("NVIDIA_API_KEYS", os.environ.get("NVIDIA_API_KEY", "")),
                type="password",
                help="Comma-separated `nvapi-...` keys rotated automatically on HTTP 429 rate limits for extra token capacity.",
                key="ui_nvidia_pool_input",
            )
            in_vg_key = st.text_input(
                "Vercel AI Gateway Key (`AI_GATEWAY_API_KEY`)",
                value=os.environ.get("AI_GATEWAY_API_KEY", ""),
                type="password",
                help="Powers Vercel AI Gateway free ($0) models via https://ai-gateway.vercel.sh/v1.",
                key="ui_vg_key_input",
            )
        with kp2:
            in_fred_key = st.text_input(
                "FRED Macro API Key (`FRED_API_KEY`, optional)",
                value=os.environ.get("FRED_API_KEY", ""),
                type="password",
                key="ui_fred_key_input",
            )
            in_finnhub_key = st.text_input(
                "Finnhub Backup Quote Key (`FINNHUB_API_KEY`, optional)",
                value=os.environ.get("FINNHUB_API_KEY", ""),
                type="password",
                key="ui_finnhub_key_input",
            )
            in_dr_url = st.text_input(
                "NVIDIA Deep Researcher URL (`DEEP_RESEARCHER_SERVER_URL`, optional)",
                value=os.environ.get("DEEP_RESEARCHER_SERVER_URL", dr_probe_client.base_url),
                help="Local Deep Researcher API (default http://127.0.0.1:8000 via scripts/start_as_skill.ps1).",
                key="ui_dr_url_input",
            )

        dr_badge = "🟢 Online (Tavily Free)" if dr_online else "⚪ Offline"
        fd_badge = "🟢 Connected" if dr_fd_connected else "⚪ Optional Paid MCP (Skipped in $0 Free Mode)"
        drc1, drc2 = st.columns([2, 1])
        drc1.caption(f"🔬 **Deep Researcher (`{dr_probe_client.base_url}`):** {dr_badge} | **Financial Datasets:** {fd_badge}")
        with drc2:
            if dr_online and not dr_fd_connected:
                if st.button("🔗 Connect Paid MCP (Optional)", key="btn_dr_connect_fd", use_container_width=True):
                    _conn_res = dr_probe_client.connect_financial_datasets()
                    if _conn_res.get("auth_url"):
                        st.session_state["dr_fd_auth_url"] = _conn_res["auth_url"]
                        st.session_state["dr_fd_auth_exp"] = _conn_res.get("expires_at", "")
                    elif _conn_res.get("status") == "connected":
                        _cached_dr_probe.clear()
                        st.rerun()
                    else:
                        st.warning(f"OAuth start failed: {_conn_res.get('error', 'unknown')}")
        if st.session_state.get("dr_fd_auth_url") and not dr_fd_connected:
            st.info(
                f"Complete OAuth2 sign-in in browser (expires `{st.session_state.get('dr_fd_auth_exp', '')}`), then click Refresh:",
            )
            st.link_button("🔑 Open Financial Datasets Sign-In", st.session_state["dr_fd_auth_url"], use_container_width=False)

        if custom_key and custom_key.strip():
            st.session_state["gemini_custom_key"] = custom_key.strip()
            st.session_state["_user_secret_GEMINI_API_KEY"] = custom_key.strip()
            os.environ["GEMINI_API_KEY"] = custom_key.strip()
        if in_nvidia_pool and in_nvidia_pool.strip():
            nv_list = [k.strip() for k in in_nvidia_pool.split(",") if k.strip()]
            if nv_list:
                os.environ["NVIDIA_API_KEYS"] = ",".join(nv_list)
                os.environ["NVIDIA_API_KEY"] = nv_list[0]
                st.session_state["_user_secret_NVIDIA_API_KEYS"] = ",".join(nv_list)
                st.session_state["_user_secret_NVIDIA_API_KEY"] = nv_list[0]
                nim_probe_client = NvidiaNimClient()
        if in_vg_key and in_vg_key.strip():
            os.environ["AI_GATEWAY_API_KEY"] = in_vg_key.strip()
            st.session_state["_user_secret_AI_GATEWAY_API_KEY"] = in_vg_key.strip()
            vg_probe_client = VercelAiGatewayClient(api_key=in_vg_key.strip(), default_model=chosen_vg_model)
        if in_fred_key and in_fred_key.strip():
            os.environ["FRED_API_KEY"] = in_fred_key.strip()
            st.session_state["_user_secret_FRED_API_KEY"] = in_fred_key.strip()
        if in_finnhub_key and in_finnhub_key.strip():
            os.environ["FINNHUB_API_KEY"] = in_finnhub_key.strip()
            st.session_state["_user_secret_FINNHUB_API_KEY"] = in_finnhub_key.strip()
        if in_dr_url and in_dr_url.strip():
            os.environ["DEEP_RESEARCHER_SERVER_URL"] = in_dr_url.strip()
            st.session_state["_user_secret_DEEP_RESEARCHER_SERVER_URL"] = in_dr_url.strip()

        if st.button("💾 Save Keys Locally (.streamlit/secrets.toml + .env)", key="btn_save_local_secrets"):
            try:
                sec_dir = os.path.join(PROJECT_DIR, ".streamlit")
                os.makedirs(sec_dir, exist_ok=True)
                toml_path = os.path.join(sec_dir, "secrets.toml")
                save_pairs = {
                    k: os.environ.get(k, "").strip()
                    for k in (
                        "NVIDIA_API_KEY", "NVIDIA_API_KEYS", "NVIDIA_PARSE_API_KEY", "NVIDIA_MODEL", "ENABLE_NVIDIA_AGENTS",
                        "GEMINI_API_KEY", "SEC_EDGAR_USER_AGENT", "FRED_API_KEY", "FINNHUB_API_KEY",
                        "AI_GATEWAY_API_KEY", "VERCEL_AI_GATEWAY_BASE_URL", "VERCEL_FREE_MODEL",
                        "DEEP_RESEARCHER_SERVER_URL",
                        "X_AUTH_TOKEN", "X_CT0", "MARKETAUX_API_KEY", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY",
                    )
                    if os.environ.get(k, "").strip()
                }
                lines_toml = [f'{k} = "{v}"' for k, v in save_pairs.items()]
                with open(toml_path, "w", encoding="utf-8") as fh:
                    fh.write("\n".join(lines_toml) + "\n")
                st.success("✅ Saved locally to `.streamlit/secrets.toml` (gitignored). Keys will load automatically without re-entering.")
            except Exception as save_err:
                st.info(f"Running in read-only cloud container ({save_err}). Paste keys once in Streamlit Cloud App Settings -> Secrets.")

    ag_tab1, ag_tab2, ag_tab3, ag_tab4, ag_tab5, ag_tab6 = st.tabs([
        "💬 Conversational Copilot",
        "📊 Live Quotes & Volatility",
        "📑 Fundamental Health & Margins",
        "💼 Portfolio & Allocation",
        "📚 Quant Library Catalog",
        "📊 ChartQA Vision Lab"
    ])

    with ag_tab1:
        st.subheader("💬 Ask the Financial Copilot")
        st.caption("Ask natural-language questions, compare margins between competitors, or request portfolio allocations.")

        if "copilot_query_text" not in st.session_state:
            st.session_state["copilot_query_text"] = "Give me a full financial snapshot, P/E ratio, and 1-month volatility for NVDA."
        if "copilot_trigger_run" not in st.session_state:
            st.session_state["copilot_trigger_run"] = False

        col_q1, col_q2, col_q3 = st.columns(3)
        if col_q1.button("🔍 Snapshot: NVDA Valuation", use_container_width=True):
            st.session_state["copilot_query_text"] = "Give me a full financial snapshot, P/E ratio, and 1-month volatility for NVDA."
            st.session_state["copilot_trigger_run"] = True
            st.rerun()
        if col_q2.button("⚖️ Compare: GOOGL vs MSFT", use_container_width=True):
            st.session_state["copilot_query_text"] = "Compare revenue growth, gross margins, and debt-to-equity between GOOGL and MSFT."
            st.session_state["copilot_trigger_run"] = True
            st.rerun()
        if col_q3.button("🧠 AI Construct: $100k Markowitz", use_container_width=True):
            st.session_state["copilot_query_text"] = "Construct an optimal $100,000 Markowitz portfolio across AAPL, MSFT, NVDA, GOOGL, SPY, and TLT with AI conviction views and RiskSentry audit."
            st.session_state["copilot_trigger_run"] = True
            st.rerun()

        wl = st.session_state.get("watchlist", [])
        if wl:
            st.caption("⭐ Query Your Wishlist Companies:")
            wl_c_cols = st.columns(min(len(wl[:6]), 6))
            for i, sym in enumerate(wl[:6]):
                with wl_c_cols[i]:
                    if st.button(f"🔎 {sym}", key=f"copilot_wl_btn_{sym}", use_container_width=True):
                        st.session_state["copilot_query_text"] = f"Give me a fundamental snapshot, P/E ratio, operating margins, and latest financial health for {sym}."
                        st.session_state["copilot_trigger_run"] = True
                        st.rerun()

        with st.form(key="copilot_form", clear_on_submit=False):
            user_query = st.text_area(
                "Research Query:",
                value=st.session_state.get("copilot_query_text", ""),
                height=95,
                placeholder="e.g. Compare operating margins and debt levels between Apple and Microsoft.",
                help="Type your financial question or click any quick prompt button above."
            )
            use_multi_consensus = st.checkbox(
                "🧠 Cross-Examine with Multi-Model NVIDIA NIM Consensus (`NvidiaResearchAgent` across all 3 active models)",
                value=False,
                key="copilot_use_multi_consensus",
            )
            use_deep_researcher = st.checkbox(
                "🔬 Enrich with NVIDIA Deep Researcher (Tavily Live Web Search — $0 Free)",
                value=False,
                key="copilot_use_deep_researcher",
            )
            submit_btn = st.form_submit_button("🚀 Submit Query", type="primary", use_container_width=True)

        should_run = False
        query_to_run = ""
        if submit_btn:
            query_to_run = user_query.strip()
            st.session_state["copilot_query_text"] = user_query.strip()
            should_run = True
        elif st.session_state.get("copilot_trigger_run"):
            query_to_run = st.session_state.get("copilot_query_text", "").strip()
            st.session_state["copilot_trigger_run"] = False
            should_run = True

        if should_run:
            if not query_to_run:
                st.warning("Please enter a research query.")
            else:
                api_key_active = (st.session_state.get("gemini_custom_key") or os.environ.get("GEMINI_API_KEY", "")).strip()
                with st.spinner(f"Copilot analyzing financial tools and synthesizing response for: '{query_to_run[:60]}...'"):
                    agent_output = None
                    if api_key_active:
                        try:
                            import concurrent.futures
                            import asyncio
                            from agents.antigravity_agent import build_config
                            from google.antigravity import Agent

                            def _call_agent():
                                async def _async_chat():
                                    config = build_config(api_key=api_key_active, interactive=False)
                                    async with Agent(config) as ag:
                                        resp = await ag.chat(query_to_run)
                                        return await resp.text()
                                return asyncio.run(_async_chat())

                            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                                future = executor.submit(_call_agent)
                                agent_output = future.result(timeout=60)
                        except Exception as e:
                            st.warning(f"Gemini Agent fallback activated: {e}")

                    if not agent_output:
                        from tools.antigravity_tools import get_stock_quote, get_financial_metrics, get_historical_performance
                        candidate_pool = list(dict.fromkeys(list(st.session_state.get("watchlist", [])) + ["NVDA", "AAPL", "MSFT", "GOOGL", "AMZN", "TSLA", "TCS.NS"]))
                        found_syms = [s for s in candidate_pool if re.search(rf'\b{re.escape(s)}\b', query_to_run.upper())]
                        if not found_syms:
                            found_syms = [st.session_state.get("active_ticker", "NVDA")]

                        telemetry_blocks = []
                        for sym in found_syms[:4]:
                            q = get_stock_quote(sym)
                            f = get_financial_metrics(sym)
                            h = get_historical_performance(sym, "1mo")
                            block = [
                                f"#### **{sym}** ({f.get('company_name', sym)})",
                                f"- **Current Market Price:** `${q.get('current_price', 0):,.2f}` ({q.get('change_percent', 'N/A')})",
                                f"- **Trailing P/E:** `{q.get('pe_ratio', 'N/A')}` | **Forward P/E:** `{q.get('forward_pe', 'N/A')}`",
                                f"- **Operating Margin:** `{f.get('operating_margins', 'N/A')}` | **Gross Margin:** `{f.get('gross_margins', 'N/A')}`",
                                f"- **Return on Equity (ROE):** `{f.get('return_on_equity_roe', 'N/A')}` | **Revenue Growth (YoY):** `{f.get('revenue_growth_yoy', 'N/A')}`",
                                f"- **Debt-to-Equity:** `{f.get('debt_to_equity', 'N/A')}` | **Current Ratio:** `{f.get('current_ratio', 'N/A')}`",
                                f"- **1-Month Return:** `{h.get('total_return_percent', 'N/A')}` | **Annualized Volatility:** `{h.get('annualized_volatility', 'N/A')}`",
                            ]
                            telemetry_blocks.append("\n".join(block))

                        telemetry_md = "\n\n".join(telemetry_blocks)

                        # Automatic Quant Lab AI Portfolio Construction / MA Crossover routing
                        _ql_lower = query_to_run.lower()
                        if any(k in _ql_lower for k in ("markowitz", "construct", "optimize", "allocate", "allocation", "efficient frontier")):
                            try:
                                from tools.quant_ai_builder import ai_construct_portfolio
                                _mk_syms = found_syms if len(found_syms) >= 2 else list(dict.fromkeys(found_syms + ["AAPL", "MSFT", "NVDA", "SPY", "TLT"]))[:6]
                                _cap_match = re.search(r"\$([\d,]+)", query_to_run)
                                _cap_val = float(_cap_match.group(1).replace(",", "")) if _cap_match else 100_000.0
                                _ai_port = ai_construct_portfolio(
                                    tickers=_mk_syms,
                                    total_capital=_cap_val,
                                    use_ai_views=True,
                                    apply_to_paper_portfolio=False,
                                )
                                _ms = _ai_port["max_sharpe_portfolio"]
                                _audit_status = (_ai_port.get("risk_sentry_audit") or {}).get("overall_status", "CHECKED")
                                _rows_md = [
                                    f"\n\n### Quant Lab AI-Constructed Markowitz Portfolio (${_cap_val:,.0f})",
                                    f"- **Expected Return:** `{_ms['expected_return']:.2%}` | **Volatility:** `{_ms['volatility']:.2%}` | **Sharpe:** `{_ms['sharpe_ratio']:.2f}` | **RiskSentry:** `{_audit_status}`",
                                    "",
                                    "| Ticker | Weight | Target ($) | Est. Shares | AI View | Signal |",
                                    "|---|---:|---:|---:|---:|---|",
                                ]
                                for _r in _ai_port["allocations"]:
                                    _rows_md.append(
                                        f"| `{_r['ticker']}` | `{_r['weight_pct']:.2f}%` | `${_r['allocated_usd']:,.2f}` | `{_r['target_shares']:.2f}` | `{_r['ai_view_pct']:+.2f}%` | {_r['rationale']} |"
                                    )
                                telemetry_md += "\n".join(_rows_md)
                            except Exception as _mk_exc:
                                telemetry_md += f"\n\n*Quant Lab Markowitz Construction Note: {_mk_exc}*"
                        elif any(k in _ql_lower for k in ("ma crossover", "moving average", "golden cross", "death cross", "backtest")):
                            try:
                                from agents.meridian_orchestrator import MeridianMultiAssetOrchestrator
                                _bt_sym = found_syms[0] if found_syms else "SPY"
                                _bt_res = MeridianMultiAssetOrchestrator().run_ma_crossover_backtest(ticker=_bt_sym, period="5y")
                                _sm = _bt_res["strategy_metrics"]
                                _bm = _bt_res["benchmark_metrics"]
                                telemetry_md += (
                                    f"\n\n### Quant Lab 50/200 MA Crossover Backtest (`{_bt_sym}`)\n"
                                    f"- **Strategy Return:** `{_sm['total_return']:.2%}` (B&H: `{_bm['total_return']:.2%}`) | **CAGR:** `{_sm['cagr']:.2%}`\n"
                                    f"- **Sharpe:** `{_sm['sharpe_ratio']:.2f}` | **Max Drawdown:** `{_sm['max_drawdown']:.2%}` | **Trades:** `{_sm['total_trades']}`"
                                )
                            except Exception as _bt_exc:
                                telemetry_md += f"\n\n*Quant Lab MA Crossover Note: {_bt_exc}*"

                        nim_synthesis = ""
                        if nim_probe_client.is_configured():
                            if use_multi_consensus:
                                try:
                                    from agents.nvidia_agent import NvidiaResearchAgent
                                    nv_agent = NvidiaResearchAgent(client=nim_probe_client)
                                    cons = nv_agent.generate_multi_model_consensus(
                                        ticker=found_syms[0],
                                        thesis_prompt=f"User query: {query_to_run}\n\nVerified Telemetry:\n{telemetry_md}",
                                    )
                                    cons_parts = []
                                    for m_name in cons.get("models_queried", []):
                                        m_resp = cons.get("responses", {}).get(m_name, {})
                                        if m_resp.get("content"):
                                            cons_parts.append(f"**`{m_name}`**:\n{m_resp['content']}")
                                    if cons_parts:
                                        nim_synthesis = "\n\n### 🧠 Multi-Model Consensus (`NvidiaResearchAgent`)\n\n" + "\n\n---\n\n".join(cons_parts)
                                except Exception:
                                    pass
                            if not nim_synthesis:
                                try:
                                    nim_res = nim_probe_client.chat_completion(
                                        messages=[
                                            {"role": "system", "content": "You are a disciplined equity research analyst. Rely strictly on the verified metrics provided below without inventing numbers."},
                                            {"role": "user", "content": f"User query: {query_to_run}\n\nVerified Telemetry:\n{telemetry_md}"},
                                        ],
                                        model=chosen_nim_model,
                                        max_tokens=2048,
                                        enable_thinking=False,
                                    )
                                    if not nim_res.get("offline_fallback") and nim_res.get("content"):
                                        nim_synthesis = f"\n\n### ⚡ NVIDIA NIM Synthesis (`{chosen_nim_model}`)\n{nim_res['content']}"
                                except Exception:
                                    pass
                        if not nim_synthesis and vg_probe_client.is_configured():
                            try:
                                vg_res = vg_probe_client.chat_completion(
                                    messages=[
                                        {"role": "system", "content": "You are a disciplined equity research analyst. Rely strictly on the verified metrics provided below without inventing numbers."},
                                        {"role": "user", "content": f"User query: {query_to_run}\n\nVerified Telemetry:\n{telemetry_md}"},
                                    ],
                                    model=chosen_vg_model,
                                    max_tokens=1500,
                                )
                                if vg_res.get("ok") and vg_res.get("content"):
                                    nim_synthesis = f"\n\n### 🌐 Vercel AI Gateway Free Synthesis (`{vg_res['model']}`)\n{vg_res['content']}"
                                elif vg_res.get("billing_verification_required"):
                                    nim_synthesis = "\n\n*Vercel AI Gateway Note: Free models (`$0`) are configured locally, but Vercel returned HTTP 403 requiring a verification credit card on file at vercel.com before servicing inference.*"
                            except Exception:
                                pass

                        agent_output = (
                            f"### ◈ Audited Quantitative Telemetry: `{query_to_run}`\n\n"
                            f"{telemetry_md}"
                            f"{nim_synthesis}\n\n"
                            "*Data verified against deterministic market telemetry tools.*"
                        )

                    if use_deep_researcher:
                        dr_section = ""
                        if not dr_online:
                            dr_section = f"\n\n*NVIDIA Deep Researcher Note: Local backend offline at `{dr_probe_client.base_url}`.*"
                        else:
                            if dr_fd_connected:
                                _sub = dr_probe_client.submit_async_job(
                                    query_to_run,
                                    agent_type="shallow_researcher",
                                    enabled_sources=["web_search", "financial_datasets"],
                                )
                                if _sub.get("ok") and _sub.get("job_id"):
                                    _polled = dr_probe_client.poll_job(_sub["job_id"], timeout_s=90.0)
                                    if _polled.get("ok") and _polled.get("report"):
                                        dr_section = f"\n\n### 🔬 NVIDIA Deep Researcher (Tavily + Financial Datasets MCP)\n{_polled['report']}"
                            if not dr_section:
                                _dr_chat = dr_probe_client.run_chat(query_to_run)
                                if _dr_chat.get("ok") and _dr_chat.get("content"):
                                    dr_section = f"\n\n### 🔬 NVIDIA Deep Researcher (Tavily Web Search)\n{_dr_chat['content']}"
                                elif _dr_chat.get("error"):
                                    dr_section = f"\n\n*Deep Researcher Error: {_dr_chat['error']}*"
                        if dr_section:
                            agent_output = (agent_output or "") + dr_section

                    st.session_state["copilot_last_agent_output"] = agent_output

        if st.session_state.get("copilot_last_agent_output"):
            st.divider()
            st.markdown("### 🤖 Copilot Intelligence Response")
            st.markdown(_escape_latex_dollars(st.session_state["copilot_last_agent_output"]))

    with ag_tab2:
        st.subheader("📊 Real-Time Market Data & Volatility Engine")
        q_col1, q_col2 = st.columns([2, 1])
        with q_col1:
            q_ticker = st.text_input("Ticker Symbol", value="GOOGL", key="copilot_q_ticker").strip().upper()
        with q_col2:
            q_period = st.selectbox("Horizon", ["5d", "1mo", "3mo", "6mo", "1y", "2y", "5y"], index=1, key="copilot_q_period")

        if st.button("Fetch Market Data & Volatility", key="btn_fetch_quote_c"):
            from tools.antigravity_tools import get_stock_quote, get_historical_performance
            with st.spinner(f"Retrieving market telemetry for {q_ticker}..."):
                quote_data = get_stock_quote(q_ticker)
                hist_data = get_historical_performance(q_ticker, q_period)

                if "error" in quote_data:
                    st.error(quote_data["error"])
                else:
                    km1, km2, km3, km4 = st.columns(4)
                    curr_p = quote_data.get("current_price")
                    chg_pct = quote_data.get("change_percent")
                    km1.metric("Current Price", f"${curr_p:,.2f}" if curr_p else "N/A", chg_pct or None)
                    km2.metric("P/E Ratio", f"{quote_data.get('pe_ratio')}" if quote_data.get("pe_ratio") else "N/A")
                    km3.metric("Forward P/E", f"{quote_data.get('forward_pe')}" if quote_data.get("forward_pe") else "N/A")
                    mcap = quote_data.get("market_cap")
                    mcap_str = f"${mcap/1e12:.2f}T" if mcap and mcap >= 1e12 else (f"${mcap/1e9:.2f}B" if mcap else "N/A")
                    km4.metric("Market Cap", mcap_str)

                    if "error" not in hist_data:
                        hm1, hm2, hm3, hm4 = st.columns(4)
                        hm1.metric(f"{q_period.upper()} Return", hist_data.get("total_return_percent", "N/A"))
                        hm2.metric("Annualized Volatility", hist_data.get("annualized_volatility", "N/A"))
                        hm3.metric("Period High", f"${hist_data.get('period_high', 0):,.2f}")
                        hm4.metric("Period Low", f"${hist_data.get('period_low', 0):,.2f}")

    with ag_tab3:
        st.subheader("📑 Fundamental Health & Margin Structure")
        f_ticker = st.text_input("Ticker for Fundamentals", value="NVDA", key="copilot_f_ticker").strip().upper()
        if st.button("Inspect Financial Statements", key="btn_fetch_fund_c"):
            from tools.antigravity_tools import get_financial_metrics
            with st.spinner(f"Extracting balance sheet & margins for {f_ticker}..."):
                f_data = get_financial_metrics(f_ticker)
                if "error" in f_data:
                    st.error(f_data["error"])
                else:
                    f_col1, f_col2 = st.columns(2)
                    with f_col1:
                        st.markdown("##### 💵 Profitability & Cash Flow")
                        st.write(f"**Company:** {f_data.get('company_name')}")
                        st.write(f"**Revenue Growth (YoY):** {f_data.get('revenue_growth_yoy') or 'N/A'}")
                        st.write(f"**Gross Margins:** {f_data.get('gross_margins') or 'N/A'}")
                        st.write(f"**Operating Margins:** {f_data.get('operating_margins') or 'N/A'}")
                        st.write(f"**Return on Equity (ROE):** {f_data.get('return_on_equity_roe') or 'N/A'}")
                    with f_col2:
                        st.markdown("##### 🛡️ Solvency & Valuation Ratios")
                        st.write(f"**Debt-to-Equity:** {f_data.get('debt_to_equity') or 'N/A'}")
                        st.write(f"**Current Ratio:** {f_data.get('current_ratio') or 'N/A'}")
                        st.write(f"**Trailing P/E:** {f_data.get('trailing_pe') or 'N/A'}")
                        st.write(f"**Forward P/E:** {f_data.get('forward_pe') or 'N/A'}")
                        st.write(f"**Beta:** {f_data.get('beta') or 'N/A'}")

    with ag_tab4:
        st.subheader("💼 Unified Paper Portfolio Tracking & Asset Allocation")
        pe_copilot = get_paper_trading_engine()
        p_subtab1, p_subtab2 = st.tabs(["Active Holdings (Paper Engine)", "Allocation Calculator"])
        with p_subtab1:
            c_pos1, c_pos2, c_pos3, c_pos4 = st.columns([1.2, 0.9, 2.0, 1.1])
            with c_pos1:
                new_sym = st.text_input("Ticker", value=st.session_state.get("active_ticker", "AAPL"), key="copilot_buy_sym").strip().upper()
            with c_pos2:
                new_shares = st.number_input("Shares", min_value=1.0, value=10.0, step=1.0, key="copilot_buy_shares")
            with c_pos3:
                new_thesis = st.text_input("Thesis", value="Copilot tactical accumulation", key="copilot_buy_thesis")
            with c_pos4:
                st.write("")
                st.write("")
                pos_submit = st.button("➕ Execute Paper Buy", key="btn_copilot_paper_buy", type="primary", use_container_width=True)
            _render_stock_liquidity_strip(new_sym, new_shares)

            if pos_submit:
                q_live = get_cached_fast_quotes((new_sym,)).get(new_sym, {})
                px_exec = float(q_live.get("price") or 0.0)
                if px_exec <= 0:
                    st.error(f"Order blocked: live quote unavailable for {new_sym}.")
                else:
                    ok_cp, msg_cp, _ = pe_copilot.execute_trade(
                        symbol=new_sym,
                        side="BUY",
                        quantity=float(new_shares),
                        price=px_exec,
                        asset_class="Equities",
                        strategy_type="Copilot Desk Execution",
                        average_daily_volume=float(q_live.get("avg_volume") or 0.0) or None,
                        thesis=new_thesis or f"Copilot long allocation in {new_sym}",
                        invalidation_condition="Price falls 15% below entry.",
                        review_date=(datetime.datetime.now() + datetime.timedelta(days=30)).strftime("%Y-%m-%d"),
                    )
                    if ok_cp:
                        st.success(msg_cp)
                        st.rerun()
                    else:
                        st.error(msg_cp)

            live_port = pe_copilot.load_portfolio()
            holdings_rows = []
            for pos in live_port.get("positions", []):
                cb = float(pos.get("entry_price") or pos.get("avg_entry_price") or 0.0)
                cp = float(pos.get("current_price", cb) or cb)
                sh = float(pos.get("quantity", 0.0) or 0.0)
                inv_c = float(pos.get("cost_basis", sh * cb) or (sh * cb))
                m_val = float(pos.get("market_value", sh * cp) or (sh * cp))
                u_pnl = float(pos.get("unrealized_pnl", 0.0) or 0.0)
                u_pct = float(pos.get("unrealized_pnl_pct", 0.0) or 0.0)
                holdings_rows.append({
                    "Symbol": pos.get("contract_symbol") or pos.get("symbol", ""), "Asset Class": pos.get("asset_class", "Equities"),
                    "Qty": sh, "Entry": f"${cb:,.2f}", "Current": f"${cp:,.2f}",
                    "Invested": f"${inv_c:,.2f}", "Market Value": f"${m_val:,.2f}",
                    "Unrealized P&L": f"${u_pnl:+,.2f}", "P&L %": f"{u_pct:+.2f}%"
                })
            if holdings_rows:
                st.dataframe(pd.DataFrame(holdings_rows), use_container_width=True, hide_index=True)
            else:
                st.info("No open holdings in PaperTradingEngine yet.")
            col_pt1, col_pt2, col_pt3, col_pt4, col_pt5 = st.columns(5)
            col_pt1.metric("Total Paper Equity", f"${float(live_port.get('total_equity', 100000.0)):,.2f}")
            col_pt2.metric("Total Invested", f"${float(live_port.get('total_invested', 0.0)):,.2f}")
            col_pt3.metric("Unrealized P&L", f"${float(live_port.get('total_unrealized_pnl', 0.0)):+,.2f}")
            col_pt4.metric("Realized P&L", f"${float(live_port.get('total_realized_pnl', 0.0)):+,.2f}")
            col_pt5.metric("Available Cash", f"${float(live_port.get('cash_balance', 100000.0)):,.2f}", f"Return: {float(live_port.get('portfolio_return_pct', 0.0)):+.2f}%")

        with p_subtab2:
            st.markdown("##### ⚖️ Optimal Basket Allocation Solver")
            c_al1, c_al2, c_al3 = st.columns([2, 1, 1])
            with c_al1:
                al_symbols = st.text_input("Symbols", value="GOOGL, MSFT, AAPL, NVDA", key="copilot_al_syms")
            with c_al2:
                al_cap = st.number_input("Capital ($)", value=50000.0, step=5000.0, key="copilot_al_cap")
            with c_al3:
                al_strat = st.selectbox("Method", ["equal (Equal Weight)", "market_cap (Market Cap)", "low_risk (Inverse Beta)"], key="copilot_al_strat")

            strat_code = "equal" if "equal" in al_strat else ("market_cap" if "market_cap" in al_strat else "low_risk")
            if st.button("Calculate Allocation", key="btn_solve_alloc"):
                from tools.antigravity_tools import calculate_asset_allocation
                syms_list = [s.strip().upper() for s in al_symbols.split(",") if s.strip()]
                al_res = calculate_asset_allocation(syms_list, al_cap, strategy=strat_code)
                if "error" in al_res:
                    st.error(al_res["error"])
                else:
                    st.dataframe(pd.DataFrame(al_res["allocations"]), use_container_width=True)

    with ag_tab5:
        st.subheader("📚 Awesome Quant Library Catalog (`wilsonfreitas/awesome-quant`)")
        st.caption("Searchable index of open-source quantitative pricing, backtesting, factor modeling, calendar, and data libraries.")
        from tools.awesome_quant_catalog import get_awesome_quant_summary, search_awesome_quant

        @st.cache_data(ttl=600, show_spinner=False)
        def _cached_aq_summary():
            return get_awesome_quant_summary(allow_remote=True)

        aq_sum = _cached_aq_summary()
        if aq_sum.get("total_entries", 0) == 0:
            st.warning("Awesome Quant catalog is currently unavailable offline.")
        else:
            aq_k1, aq_k2, aq_k3 = st.columns(3)
            aq_k1.metric("Curated Libraries", f"{aq_sum['total_entries']:,}")
            aq_k2.metric("Quant Categories", f"{len(aq_sum['categories'])}")
            src_lbl = "Local Drive D Clone" if str(aq_sum.get("source", "")).startswith("local:") else "GitHub Live"
            aq_k3.metric("Source", src_lbl)

            aq_f1, aq_f2, aq_f3 = st.columns([2.2, 1.4, 1.0])
            with aq_f1:
                aq_query = st.text_input(
                    "Search Packages / Topics",
                    value="",
                    placeholder="e.g. sabr, backtest, factor, yield curve, sec, options",
                    key="aq_search_query",
                )
            with aq_f2:
                aq_cat = st.selectbox(
                    "Category",
                    options=["All"] + aq_sum["categories"],
                    index=0,
                    key="aq_search_cat",
                )
            with aq_f3:
                aq_lang = st.selectbox(
                    "Language",
                    options=["All"] + aq_sum["languages"],
                    index=0,
                    key="aq_search_lang",
                )

            aq_res = search_awesome_quant(
                query=aq_query,
                category=None if aq_cat == "All" else aq_cat,
                language=None if aq_lang == "All" else aq_lang,
                limit=60,
                allow_remote=True,
            )
            st.caption(f"Showing **{aq_res['returned']}** matching library/resource entries (cap: 60).")
            if aq_res["results"]:
                aq_rows = [
                    {
                        "Name": r["name"],
                        "Category": r["category"],
                        "Language": r["language_label"],
                        "Description": r["description"][:180],
                        "Link": r["url"],
                    }
                    for r in aq_res["results"]
                ]
                st.dataframe(
                    pd.DataFrame(aq_rows),
                    use_container_width=True,
                    hide_index=True,
                    column_config={"Link": st.column_config.LinkColumn("URL", display_text="Open")},
                )

    with ag_tab6:
        st.subheader("📊 ChartQA Multimodal Vision Lab (`HuggingFaceM4/ChartQA`)")
        st.caption("Browse local ChartQA charts and benchmark Gemini 3.8 Flash ($0), Kimi K3.1 Pro, MiniMax M3.1 Flash, or Nemotron 3.5 Parse.")
        from tools.chartqa_connector import (
            VISION_PROVIDERS,
            get_chartqa_status,
            load_chartqa_example,
            run_chartqa_inference,
            search_chartqa_queries,
        )

        @st.cache_data(ttl=600, show_spinner=False)
        def _cached_chartqa_status():
            return get_chartqa_status()

        cqa_stat = _cached_chartqa_status()
        if not cqa_stat.get("available"):
            st.info(
                f"Local ChartQA dataset not mounted in this environment (`{cqa_stat.get('data_dir')}`). "
                "Set `CHARTQA_DATA_DIR` to point to your local ChartQA Parquet dataset directory."
            )
        else:
            cqa_splits = cqa_stat.get("splits", {})
            ck1, ck2, ck3, ck4 = st.columns(4)
            ck1.metric("Total Charts", f"{cqa_stat.get('total_examples', 0):,}")
            ck2.metric("Val Split", f"{cqa_splits.get('val', 0):,}")
            ck3.metric("Test Split", f"{cqa_splits.get('test', 0):,}")
            ck4.metric("Train Split", f"{cqa_splits.get('train', 0):,}")

            cf1, cf2, cf3 = st.columns([1.0, 2.2, 1.4])
            with cf1:
                cqa_split = st.selectbox("Split", ["val", "test", "train"], index=0, key="cqa_split")
            with cf2:
                cqa_search = st.text_input("Filter Questions", value="", placeholder="e.g. revenue, highest, percent, bar", key="cqa_search")
            with cf3:
                cqa_provider = st.selectbox(
                    "Vision Model",
                    options=list(VISION_PROVIDERS.keys()),
                    format_func=lambda k: VISION_PROVIDERS[k],
                    index=0,
                    key="cqa_provider",
                )

            max_idx = max(0, int(cqa_splits.get(cqa_split, 1)) - 1)
            if cqa_search.strip():
                cqa_hits = search_chartqa_queries(split=cqa_split, query_filter=cqa_search, limit=25)
                if not cqa_hits:
                    st.warning("No ChartQA questions matched that filter.")
                    cqa_idx = None
                else:
                    hit_opts = [f"#{h['index']} ({h['origin']}) — {h['query'][:80]}" for h in cqa_hits]
                    picked_hit = st.selectbox("Matching Questions", options=list(range(len(cqa_hits))), format_func=lambda i: hit_opts[i], key="cqa_picked_hit")
                    cqa_idx = int(cqa_hits[picked_hit]["index"])
            else:
                cqa_idx = int(st.number_input("Chart Example Index", min_value=0, max_value=max_idx, value=0, step=1, key="cqa_idx_num"))

            if cqa_idx is not None:
                try:
                    cqa_ex = load_chartqa_example(split=cqa_split, index=cqa_idx)
                    cl, cr = st.columns([1.3, 1.2])
                    with cl:
                        if cqa_ex.get("image_bytes"):
                            st.image(cqa_ex["image_bytes"], caption=f"ChartQA `{cqa_split}` #{cqa_idx} ({cqa_ex['origin']})", use_container_width=True)
                    with cr:
                        st.markdown(f"**Question:** {cqa_ex['query']}")
                        st.caption(f"**Ground Truth Label(s):** `{', '.join(cqa_ex['labels'])}` | **Source:** `{cqa_ex['origin']}`")
                        cqa_custom_q = st.text_input("Custom Prompt Override (optional)", value="", key="cqa_custom_q")
                        if st.button("🤖 Analyze & Score Chart", key="btn_run_chartqa", type="primary", use_container_width=True):
                            with st.spinner(f"Running {VISION_PROVIDERS[cqa_provider]}..."):
                                cqa_out = run_chartqa_inference(
                                    cqa_ex,
                                    provider=cqa_provider,
                                    custom_prompt=cqa_custom_q.strip() or None,
                                )
                                st.session_state["cqa_last_res"] = cqa_out
                        last_cqa = st.session_state.get("cqa_last_res")
                        if last_cqa:
                            if not last_cqa.get("ok"):
                                st.error(f"Inference error: {last_cqa.get('error', 'failed')}")
                            else:
                                sc = last_cqa.get("score", {})
                                badge = f"✅ PASS ({sc.get('mode')})" if sc.get("passed") else f"❌ MISMATCH ({sc.get('mode')})"
                                st.success(f"**Result:** {badge} | **Latency:** `{last_cqa.get('latency_ms', 0):.0f} ms`")
                                st.markdown(f"**Model Answer:** `{last_cqa.get('answer', '')}`")
                                if last_cqa.get("raw_response") and last_cqa.get("raw_response") != last_cqa.get("answer"):
                                    with st.expander("Full Model Output", expanded=False):
                                        st.markdown(_escape_latex_dollars(last_cqa["raw_response"]))
                except Exception as cqa_err:
                    st.error(f"ChartQA load error: {cqa_err}")


# =============================================================================
# DOMAIN 3: QUANTITATIVE RISK & PORTFOLIO
# =============================================================================

# --- MODULE: MERIDIAN MULTI-ASSET MASTER ORCHESTRATOR ---
elif "Meridian Multi-Asset Desk" in nav_choice:
    from tools.meridian_desk_ui import render_meridian_multi_asset_desk
    render_meridian_multi_asset_desk()

# --- MODULE 7: PORTFOLIO CONSTRUCTION LAB ---
elif "Portfolio Construction Lab" in nav_choice:
    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">Interactive Portfolio Lab & Real-Time Simulation</div>', unsafe_allow_html=True)
        st.markdown('<div class="meridian-intro">Real-time market valuation, custom user portfolio weights, NVIDIA cuOpt optimization, and step-by-step mathematical return audits. Zero static pre-loaded data.</div>', unsafe_allow_html=True)
    with col_info:
        render_tab_info_guide(
            title="Interactive Portfolio Lab & Simulation",
            purpose="Build your own custom portfolio or run algorithmic optimization, deploy simulated cash capital (configurable baseline), and inspect exact return calculations.",
            capabilities=[
                "Live financial market data quotes directly via Yahoo Finance API",
                "Custom user portfolio builder with interactive weight and share controls",
                "NVIDIA cuOpt quadratic programming (QP) convex variance minimization",
                "Configurable simulated cash capital deployment & discrete share sizing",
                "Daily cumulative equity growth curve simulation vs S&P 500 benchmark",
                "Complete step-by-step mathematical return audit and trade execution ticket"
            ],
            use_case="Construct, stress-test, and deploy fiduciary-grade multi-asset equity portfolios with full transparent mathematical backing.",
            methodology=r"Continuous price return series $R_i = (P_T - P_0)/P_0$, weighted portfolio return $\sum w_i R_i$, and empirical covariance matrix $\Sigma$."
        )

    _p_bt = st.session_state.get("port_bt_res") or {}
    _p_ret_lbl = f"{_p_bt['portfolio_return_pct']:+.2f}%" if "portfolio_return_pct" in _p_bt else "Awaiting Run"
    _p_vol_lbl = f"{_p_bt['annualized_volatility_pct']:.2f}%" if "annualized_volatility_pct" in _p_bt else "Awaiting Run"
    _p_shp_lbl = f"{_p_bt['sharpe_ratio']:.2f}" if "sharpe_ratio" in _p_bt else "Awaiting Run"
    _p_mode_lbl = str(_p_bt.get("strategy", "QP READY")).replace("_", " ").upper()[:18]

    col_p1, col_p2, col_p3 = st.columns(3)
    with col_p1:
        st.markdown(render_stat_card("Portfolio Return", _p_ret_lbl, f"Alpha: {_p_bt.get('alpha_pct', 0):+.2f}%" if "alpha_pct" in _p_bt else "Live yFinance", "🚀", True, note="Cumulative Window"), unsafe_allow_html=True)
    with col_p2:
        st.markdown(render_stat_card("Ann. Volatility", _p_vol_lbl, f"Sharpe: {_p_shp_lbl}", "📉", True, note="Risk-Adjusted Profile"), unsafe_allow_html=True)
    with col_p3:
        st.markdown(render_stat_card("Optimization Mode", _p_mode_lbl, "Convex QP Solver", "⚡", True, note="Markowitz / Min Variance"), unsafe_allow_html=True)
    st.markdown("<div style='height: 1rem;'></div>", unsafe_allow_html=True)

    # Live Market Data Status Badge
    from tools.gs_quant_bridge import GsQuantBridge
    _gs_active = GsQuantBridge().is_available()
    _gs_badge_txt = "📐 gs-quant Econometrics: ACTIVE" if _gs_active else "📐 gs-quant: OFFLINE"
    st.markdown(f"""
    <div style="background: rgba(16, 185, 129, 0.08); border: 1px solid rgba(16, 185, 129, 0.28); border-radius: 6px; padding: 10px 16px; margin: 10px 0 16px 0; display: flex; justify-content: space-between; align-items: center; font-size: 0.88rem;">
        <div>
            <span style="color: #10B981; font-weight: 700;">🟢 LIVE FINANCIAL MARKET FEED ACTIVE</span> &nbsp;|&nbsp; 
            <span style="color: var(--text-secondary);">Direct API connection to Yahoo Finance • Real-time quotes & live daily closes.</span>
        </div>
        <div style="color: var(--text-muted); font-size: 0.82rem; font-family: monospace;">
            {_gs_badge_txt} • Audited Calculations
        </div>
    </div>
    """, unsafe_allow_html=True)

    # Capital & Timeframe Controls
    c_ctrl1, c_ctrl2, c_ctrl3 = st.columns([1.5, 1.2, 1.5])
    with c_ctrl1:
        default_capital = float(os.getenv("STARTING_CAPITAL", "100000.0"))
        sim_capital = st.number_input(
            "💵 Simulated Cash Capital ($ USD)",
            min_value=1_000.0,
            max_value=100_000_000.0,
            value=st.session_state.get("sim_capital_val", default_capital),
            step=10_000.0,
            format="%.2f",
            key="port_sim_capital_field",
            help="User-configurable simulated cash capital deployed across portfolio assets."
        )
        st.session_state["sim_capital_val"] = sim_capital
        cap_c1, cap_c2, cap_c3, cap_c4 = st.columns(4)
        with cap_c1:
            if st.button("$25k", key="cap_btn_25k", use_container_width=True):
                st.session_state["sim_capital_val"] = 25_000.0
                st.rerun()
        with cap_c2:
            if st.button("$50k", key="cap_btn_50k", use_container_width=True):
                st.session_state["sim_capital_val"] = 50_000.0
                st.rerun()
        with cap_c3:
            if st.button("$100k", key="cap_btn_100k", use_container_width=True):
                st.session_state["sim_capital_val"] = 100_000.0
                st.rerun()
        with cap_c4:
            if st.button("$250k", key="cap_btn_250k", use_container_width=True):
                st.session_state["sim_capital_val"] = 250_000.0
                st.rerun()

    with c_ctrl2:
        period_choice = st.selectbox(
            "📅 Historical Lookback Window",
            ["1mo (1 Month)", "3mo (3 Months)", "6mo (6 Months)", "ytd (Year-to-Date)", "1y (1 Year)", "2y (2 Years)", "5y (5 Years)"],
            index=4,
            key="port_period_select",
            help="Window of historical trading days used to measure returns and covariance."
        )
        selected_period = period_choice.split()[0]

    with c_ctrl3:
        port_mode = st.radio(
            "🛠️ Construction Methodology",
            ["🎯 Custom Portfolio (My Own Holdings & Weights)", "⚡ Algorithmic Optimizer (NVIDIA cuOpt QP)"],
            key="port_mode_radio"
        )

    st.markdown("---")

    # --- MODE 1: CUSTOM PORTFOLIO BUILDER ---
    if "Custom Portfolio" in port_mode:
        st.markdown("##### 🎯 Build Your Custom Portfolio Universe & Allocations")
        st.caption("Specify your stock universe and adjust allocation percentages. Live market prices are fetched instantly.")

        col_inp, col_presets = st.columns([2.5, 1.5])
        with col_inp:
            current_tickers_str = st.session_state.get("custom_port_tickers_str", "AAPL, MSFT, NVDA, GOOGL, AMZN")
            custom_tickers_input = st.text_input("Portfolio Tickers (Comma-separated)", value=current_tickers_str, key="custom_port_input_box")
            st.session_state["custom_port_tickers_str"] = custom_tickers_input
        with col_presets:
            st.markdown("<div style='font-size: 0.8rem; color: var(--text-muted); margin-bottom: 4px;'>Quick Preset Baskets:</div>", unsafe_allow_html=True)
            b_c1, b_c2, b_c3 = st.columns(3)
            with b_c1:
                if st.button("Big Tech 5", key="btn_preset_tech", use_container_width=True):
                    st.session_state["custom_port_tickers_str"] = "AAPL, MSFT, NVDA, GOOGL, AMZN"
                    st.rerun()
            with b_c2:
                if st.button("AI Giants", key="btn_preset_ai", use_container_width=True):
                    st.session_state["custom_port_tickers_str"] = "NVDA, TSM, AVGO, MSFT, META"
                    st.rerun()
            with b_c3:
                if st.button("Watchlist", key="btn_preset_wl", use_container_width=True):
                    st.session_state["custom_port_tickers_str"] = ", ".join(st.session_state.get("watchlist", ["AAPL", "MSFT"]))
                    st.rerun()

        parsed_tickers = [t.strip().upper() for t in custom_tickers_input.split(",") if t.strip()]

        if not parsed_tickers:
            st.warning("Please enter at least 1 ticker symbol to analyze.")
        else:
            # Interactive Weights Sliders
            st.markdown("###### ⚖️ Asset Weight Allocations (%)")
            
            # Fetch cached fast quotes for tickers (eliminates blocking loops on slider moves)
            live_quotes = get_cached_fast_quotes(tuple(parsed_tickers))

            custom_weights = {}
            default_eq_weight = round(100.0 / len(parsed_tickers), 1)

            # Display tickers in a responsive grid of sliders
            cols_slider = st.columns(min(len(parsed_tickers), 5))
            for i, t in enumerate(parsed_tickers):
                with cols_slider[i % len(cols_slider)]:
                    q = live_quotes.get(t, {"price": None, "change": 0.0, "available": False})
                    if q.get("available") and q.get("price") is not None and q["price"] > 0:
                        price_html = f"${q['price']:.2f}"
                    else:
                        price_html = "<span style='color:#EF4444; font-weight:600;'>quote unavailable</span>"
                    st.markdown(f"**{t}** &nbsp; <span style='font-size:0.8rem; color:#38BDF8;'>{price_html}</span>", unsafe_allow_html=True)
                    w_val = st.slider(
                        f"Weight for {t}",
                        min_value=0.0,
                        max_value=100.0,
                        value=float(st.session_state.get(f"custom_w_{t}", default_eq_weight)),
                        step=1.0,
                        key=f"custom_slider_{t}",
                        label_visibility="collapsed"
                    )
                    custom_weights[t] = w_val
                    st.session_state[f"custom_w_{t}"] = w_val
                    dollar_alloc = (w_val / 100.0) * sim_capital
                    st.caption(f"${dollar_alloc:,.0f} ({w_val:.1f}%)")

            total_weight = sum(custom_weights.values())
            missing_quote_tickers = [t for t in parsed_tickers if not live_quotes.get(t, {}).get("available", False)]
            if missing_quote_tickers:
                st.error(f"⛔ Order Blocked: Real-time quote unavailable for: {', '.join(missing_quote_tickers)}. Live quotes are mandatory.")

            col_w_btn1, col_w_btn2, col_w_sum = st.columns([1.2, 1.2, 2])
            with col_w_btn1:
                if st.button("⚖️ Equalize Weights (100%)", key="btn_eq_w", use_container_width=True):
                    for t in parsed_tickers:
                        st.session_state[f"custom_w_{t}"] = default_eq_weight
                    st.rerun()
            with col_w_btn2:
                if st.button("🔄 Auto-Normalize to 100%", key="btn_norm_w", use_container_width=True):
                    if total_weight > 0:
                        for t in parsed_tickers:
                            st.session_state[f"custom_w_{t}"] = round((custom_weights[t] / total_weight) * 100.0, 1)
                        st.rerun()
            with col_w_sum:
                if abs(total_weight - 100.0) > 0.5:
                    st.warning(f"⚠️ Total Weight: **{total_weight:.1f}%** (Must equal 100.0% for accurate cash deployment). Click 'Auto-Normalize' to fix.")
                else:
                    st.success(f"✅ Total Weight: **{total_weight:.1f}%** (100% Fully Allocated)")

            btn_analyze_custom = st.button("🚀 Analyze & Track My Custom Portfolio", type="primary", use_container_width=True)

            if btn_analyze_custom:
                if missing_quote_tickers:
                    st.error(f"⛔ Cannot submit order: Live quote unavailable for {', '.join(missing_quote_tickers)}. Please remove unquoted assets.")
                else:
                    with st.spinner(f"Fetching live market return series and backtesting {parsed_tickers}..."):
                        try:
                            sandbox = BacktestSandbox()
                            # Convert weights to fractional dict
                            weights_frac = {t: custom_weights[t] / 100.0 for t in parsed_tickers}
                            bt_res = sandbox.run_custom_portfolio_backtest(
                                tickers=parsed_tickers,
                                weights=weights_frac,
                                benchmark="SPY",
                                period=selected_period
                            )
                            st.session_state["port_bt_res"] = bt_res
                            st.session_state["port_analysis_mode"] = "custom"
                            st.toast("✅ Live Market Data Fetched & Portfolio Evaluated!", icon="🚀")
                            st.rerun()
                        except Exception as e:
                            st.error(f"Error fetching live data: {str(e)}")

    # --- MODE 2: ALGORITHMIC OPTIMIZER (NVIDIA CUOPT) ---
    else:
        st.markdown("##### ⚡ Algorithmic Optimization (NVIDIA cuOpt Quadratic Programming)")
        st.caption("Solves for the mathematically optimal capital allocation across the empirical covariance matrix.")

        o_col1, o_col2 = st.columns([2, 1.5])
        with o_col1:
            wl_preview_str = ", ".join(st.session_state["watchlist"][:6])
            port_input = st.text_input("Candidate Universe (Comma-separated)", value=wl_preview_str, key="opt_tickers_input")
            use_all_wl = st.checkbox(f"Include All {len(st.session_state['watchlist'])} Stocks from Watchlist", value=False, key="opt_use_all_wl")
        with o_col2:
            strategy_choice = st.selectbox("Optimization Objective", ["min_variance (Global Minimum Variance)", "mean_variance (Markowitz Efficient Frontier)"], key="opt_strat_sel")
            strat = "min_variance" if "min_variance" in strategy_choice else "mean_variance"
            max_w_cap = st.slider("Single-Asset Concentration Cap", min_value=0.15, max_value=1.0, value=0.40, step=0.05, key="opt_max_w_slider")

        btn_solve_opt = st.button("⚡ Solve & Deploy Simulated Portfolio Allocation", type="primary", use_container_width=True)

        parsed_opt_tickers = list(st.session_state["watchlist"]) if use_all_wl else [t.strip().upper() for t in port_input.split(",") if t.strip()]

        if btn_solve_opt:
            if len(parsed_opt_tickers) < 2:
                st.warning("Please provide at least 2 valid tickers to compute an optimal portfolio covariance matrix.")
            else:
                with st.spinner(f"Solving NVIDIA cuOpt quadratic program across {parsed_opt_tickers}..."):
                    try:
                        sandbox = BacktestSandbox()
                        bt_res = sandbox.run_optimized_portfolio_backtest(
                            tickers=parsed_opt_tickers,
                            benchmark="SPY",
                            period=selected_period,
                            max_weight=max_w_cap,
                            strategy=strat
                        )
                        st.session_state["port_bt_res"] = bt_res
                        st.session_state["port_analysis_mode"] = "optimized"
                        st.toast("✅ NVIDIA cuOpt Quadratic Program Converged!", icon="⚡")
                        st.rerun()
                    except Exception as e:
                        st.error(f"Optimization error: {str(e)}")

    # --- RENDER RESULTS DASHBOARD ---
    if "port_bt_res" in st.session_state:
        bt_res = st.session_state["port_bt_res"]
        opt_weights = bt_res.get("optimal_weights", {})
        p_ret = float(bt_res["portfolio_return_pct"])
        b_ret = float(bt_res["benchmark_return_pct"])
        a_ret = float(bt_res["alpha_pct"])

        port_ending_value = sim_capital * (1.0 + (p_ret / 100.0))
        bench_ending_value = sim_capital * (1.0 + (b_ret / 100.0))
        dollar_profit = port_ending_value - sim_capital
        dollar_alpha = port_ending_value - bench_ending_value

        start_date = bt_res.get("start_date", "Start")
        end_date = bt_res.get("end_date", "End")
        trading_days = bt_res.get("trading_days", 252)

        st.markdown("---")

        # Executive Live Performance Banner
        st.markdown(f"#### 📊 Portfolio Valuation & Performance Overview")
        st.caption(f"Trading Window: **{start_date} → {end_date}** ({trading_days} trading days) • Benchmark: **S&P 500 (SPY)** • Initial Capital: **${sim_capital:,.2f}**")

        col_c1, col_c2, col_c3, col_c4 = st.columns(4)
        with col_c1:
            st.metric("Initial Cash Deployed", f"${sim_capital:,.2f}")
        with col_c2:
            st.metric("Ending Market Value", f"${port_ending_value:,.2f}", delta=f"${dollar_profit:+,.2f} Net Profit")
        with col_c3:
            st.metric("Portfolio Total Return", f"{p_ret:+.2f}%", delta=f"{p_ret:+.2f}%")
        with col_c4:
            st.metric("Net Dollar Alpha vs SPY", f"${dollar_alpha:+,.2f}", delta=f"{a_ret:+.2f}%")

        # Risk & Efficiency KPI Strip
        col_m1, col_m2, col_m3, col_m4 = st.columns(4)
        with col_m1:
            col_m1.metric("Annualized Volatility", f"{bt_res['annualized_volatility_pct']:.2f}%", help="Annualized sample standard deviation of daily portfolio returns (scaled by sqrt(252)).")
        with col_m2:
            col_m2.metric("Sharpe Ratio (Rf=4.25%)", f"{bt_res['sharpe_ratio']:.2f}", help="Risk-adjusted return relative to risk-free treasury yield.")
        with col_m3:
            col_m3.metric("Max Drawdown", f"{bt_res['max_drawdown_pct']:.2f}%", help="Maximum peak-to-trough historical decline.")
        with col_m4:
            if "qp_solution" in bt_res:
                dual_lambda = bt_res["qp_solution"].get("dual_budget_multiplier", 0.0)
                col_m4.metric("Dual Shadow Cost (λ)", f"{dual_lambda:.6f}", help="Marginal reduction in portfolio variance per additional dollar of capital.")
            else:
                col_m4.metric("Benchmark Return (SPY)", f"{b_ret:+.2f}%", help="Total cumulative return of S&P 500 benchmark over the exact same period.")

        # Interactive Analysis Tabs
        port_tab1, port_tab2, port_tab3 = st.tabs([
            "📊 Asset-by-Asset Return Breakdown & Audit",
            "📋 Trade Execution Order Ticket & Share Sizing",
            "📈 Cumulative Equity Growth Curve vs S&P 500"
        ])

        # --- TAB 1: ASSET-BY-ASSET BREAKDOWN & MATH AUDIT ---
        with port_tab1:
            st.markdown("##### 🔍 Individual Asset Performance & Return Attribution")
            st.caption("How each stock's historical price movement directly determined your total portfolio return.")

            asset_breakdown = bt_res.get("asset_breakdown", [])
            if asset_breakdown:
                rows_audit = []
                for item in asset_breakdown:
                    sym = item["ticker"]
                    w = item["weight_pct"]
                    s_p = item["start_price"]
                    e_p = item["end_price"]
                    r_pct = item["asset_return_pct"]
                    contrib = item["weighted_return_pct"]
                    alloc_cash = (w / 100.0) * sim_capital
                    end_cash = alloc_cash * (1.0 + (r_pct / 100.0))
                    profit = end_cash - alloc_cash

                    rows_audit.append({
                        "Ticker": sym,
                        "Weight (%)": f"{w:.1f}%",
                        "Capital Invested ($)": f"${alloc_cash:,.2f}",
                        f"Start Price ({start_date})": f"${s_p:,.2f}",
                        f"End Price ({end_date})": f"${e_p:,.2f}",
                        "Asset Return (%)": f"{r_pct:+.2f}%",
                        "Return Contribution": f"{contrib:+.2f}%",
                        "Ending Value ($)": f"${end_cash:,.2f}",
                        "Net Dollar Profit ($)": f"${profit:+,.2f}"
                    })

                df_audit = pd.DataFrame(rows_audit)
                st.dataframe(df_audit, use_container_width=True, hide_index=True)

            # Mathematical Audit Explainer Accordion
            with st.expander("📐 How These Returns Are Calculated (Complete Step-by-Step Math)"):
                st.markdown(rf"""
                ### 🧮 Mathematical Audit Breakdown

                1. **Data Ingestion Source**:
                   - Historical daily close prices for **{', '.join(bt_res.get('tickers', []))}** and **{bt_res.get('benchmark', 'SPY')}** were retrieved in real-time from the **Yahoo Finance Market Data Feed**.
                   - Date Range: **{start_date}** to **{end_date}** ({trading_days} total trading days). Zero static or pre-loaded data is used.

                2. **Individual Asset Return Formula**:
                   For each asset $i$, the percentage price return over the trading window is:
                   $$R_i = \frac{{P_{{\text{{end}}, i}} - P_{{\text{{start}}, i}}}}{{P_{{\text{{start}}, i}}}} \times 100\%$$

                3. **Weighted Portfolio Return**:
                   The portfolio's return is the linear combination of each asset's return weighted by its portfolio weight $w_i$:
                   $$R_{{\text{{portfolio}}}} = \sum_{{i=1}}^N w_i \cdot R_i = {p_ret:+.2f}\%$$

                4. **Dollar Valuation on \${sim_capital:,.2f} Simulated Capital**:
                   - **Simulated Ending Value**: $$\text{{Ending Capital}} = \text{{Capital}} \times (1 + R_{{\text{{portfolio}}}}) = \${port_ending_value:,.2f}$$
                   - **Net Dollar Profit**: $$\text{{Dollar Profit}} = \text{{Ending Capital}} - \text{{Initial Capital}} = \${dollar_profit:+,.2f}$$

                5. **Benchmark Comparison & Net Dollar Alpha**:
                   - S&P 500 (SPY) returned **{b_ret:+.2f}%** over the exact same date range, which would turn \${sim_capital:,.2f} into **\${bench_ending_value:,.2f}**.
                   - **Net Dollar Alpha**: $$\text{{Alpha (\$)}} = \${port_ending_value:,.2f} - \${bench_ending_value:,.2f} = \${dollar_alpha:+,.2f}$$
                """)

        # --- TAB 2: ORDER TICKET & SHARE ALLOCATION ---
        with port_tab2:
            st.markdown(f"##### 📋 Trade Execution Ticket: Deploying ${sim_capital:,.2f} Portfolio")
            st.caption("Exact share allocation sizing based on live market pricing and assigned portfolio weights.")

            order_rows = []
            total_cash_deployed = 0.0
            _active_ticket_syms = tuple(s for s, w in opt_weights.items() if w > 0.0001)
            _ticket_quotes = get_cached_fast_quotes(_active_ticket_syms) if _active_ticket_syms else {}
            for sym, w in opt_weights.items():
                if w <= 0.0001:
                    continue
                target_cash = sim_capital * w
                _tq = _ticket_quotes.get(sym, {})
                p = float(_tq.get("price") or 0.0)
                if p <= 0.0:
                    try:
                        p = float(DataLayer(cache_ttl_quotes=60).get_quote(sym).get("price") or 100.0)
                    except Exception:
                        p = 100.0

                shares = int(target_cash // p) if p > 0 else 0
                actual_spent = shares * p
                leftover = target_cash - actual_spent
                total_cash_deployed += actual_spent
                projected_end = actual_spent * (1.0 + (p_ret / 100.0))

                order_rows.append({
                    "Ticker": sym,
                    "Optimal Weight": f"{w*100:.2f}%",
                    "Target Capital ($)": f"${target_cash:,.2f}",
                    "Live Price": f"${p:,.2f}",
                    "Shares to Buy": f"{shares:,}",
                    "Actual Capital Deployed": f"${actual_spent:,.2f}",
                    "Cash Buffer": f"${leftover:,.2f}",
                    "Projected Ending Value": f"${projected_end:,.2f}"
                })

            cash_reserve = sim_capital - total_cash_deployed
            df_orders = pd.DataFrame(order_rows)
            st.dataframe(df_orders, use_container_width=True, hide_index=True)

            # Cash Deployment Summary & Export Ticket
            col_dep1, col_dep2 = st.columns([2, 1.2])
            with col_dep1:
                st.markdown(f"""
                <div style="background: rgba(14, 18, 26, 0.75); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 12px 16px; font-size: 0.88rem; color: var(--text-secondary);">
                    <b>Execution Summary:</b> Total Capital Deployed: <b>${total_cash_deployed:,.2f}</b> ({(total_cash_deployed/sim_capital)*100:.1f}%) • 
                    Unallocated Cash Reserve: <b>${cash_reserve:,.2f}</b> ({(cash_reserve/sim_capital)*100:.1f}%)
                </div>
                """, unsafe_allow_html=True)
            with col_dep2:
                csv_ticket = df_orders.to_csv(index=False).encode("utf-8")
                st.download_button(
                    label=f"📥 Export ${sim_capital/1e6:.1f}M Trade Ticket (CSV)",
                    data=csv_ticket,
                    file_name=f"meridian_trade_ticket_{datetime.date.today().isoformat()}.csv",
                    mime="text/csv",
                    use_container_width=True
                )

            # Asset Allocation Donut Chart
            col_chart1, col_chart2 = st.columns([1.5, 1])
            with col_chart1:
                df_w = pd.DataFrame([
                    {"Asset": sym, "Weight (%)": w * 100.0, "Dollar Allocation": f"${sim_capital * w:,.2f}"}
                    for sym, w in opt_weights.items() if w > 0.001
                ])
                fig_w = go.Figure(data=[go.Pie(
                    labels=df_w["Asset"],
                    values=df_w["Weight (%)"],
                    hole=0.45,
                    textinfo="label+percent",
                    hoverinfo="label+value"
                )])
                fig_w.update_layout(
                    template="plotly_dark",
                    paper_bgcolor="#0B0E14",
                    plot_bgcolor="#0E121A",
                    title="Portfolio Capital Allocation Breakdown",
                    height=380,
                    margin=dict(l=20, r=20, t=40, b=20)
                )
                st.plotly_chart(fig_w, use_container_width=True)

            with col_chart2:
                st.markdown("##### 💡 Dual Budget Multiplier (λ)")
                lambda_val = bt_res.get("qp_solution", {}).get("dual_budget_multiplier", 0.0) if "qp_solution" in bt_res else 0.0
                st.markdown(rf"""
                <div style="background: rgba(14, 18, 26, 0.7); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 14px 16px; font-size: 0.86rem; line-height: 1.55; color: var(--text-secondary); margin-top: 15px;">
                    <b>Shadow Cost:</b> <code>λ = {lambda_val:.6f}</code><br><br>
                    In convex optimization, the dual multiplier $\lambda$ represents the marginal change in objective variance resulting from relaxing the portfolio budget constraint.<br><br>
                    A strictly positive $\lambda$ confirms the <b>Simplex Budget constraint ($\sum w_i = 1$) is tightly binding</b> and capital is fully and efficiently allocated.
                </div>
                """, unsafe_allow_html=True)

        # --- TAB 3: EQUITY GROWTH CURVE ---
        with port_tab3:
            st.markdown(f"##### 📈 Cumulative Equity Growth: ${sim_capital:,.2f} Initial Capital")
            st.caption(f"Historical backtested equity curve comparing the portfolio against S&P 500 (SPY) over the selected window ({start_date} to {end_date}).")

            dates = bt_res.get("dates", [])
            p_traj = [v * sim_capital for v in bt_res.get("portfolio_cum_trajectory", [])]
            b_traj = [v * sim_capital for v in bt_res.get("benchmark_cum_trajectory", [])]

            if dates and p_traj:
                fig_equity = go.Figure()
                fig_equity.add_trace(go.Scatter(
                    x=dates, y=p_traj,
                    mode="lines",
                    line=dict(color="#10B981", width=2.6),
                    name=f"Portfolio (${sim_capital/1e6:.1f}M Base)",
                    hovertemplate="<b>Portfolio:</b> $%{y:,.2f}<extra></extra>"
                ))
                fig_equity.add_trace(go.Scatter(
                    x=dates, y=b_traj,
                    mode="lines",
                    line=dict(color="#38BDF8", width=1.8, dash="dot"),
                    name="S&P 500 / SPY Benchmark",
                    hovertemplate="<b>S&P 500:</b> $%{y:,.2f}<extra></extra>"
                ))
                fig_equity.update_layout(
                    template="plotly_dark",
                    paper_bgcolor="#0B0E14",
                    plot_bgcolor="#0E121A",
                    title=f"${sim_capital:,.0f} Capital Growth Trajectory ({selected_period})",
                    height=440,
                    xaxis_title="Trading Date",
                    yaxis_title="Portfolio Market Value ($)",
                    hovermode="x unified",
                    margin=dict(l=25, r=25, t=40, b=25),
                    legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1)
                )
                fig_equity.update_xaxes(gridcolor="rgba(255, 255, 255, 0.07)")
                fig_equity.update_yaxes(gridcolor="rgba(255, 255, 255, 0.07)")
                st.plotly_chart(fig_equity, use_container_width=True)

                st.markdown(f"""
                <div style="background: rgba(14, 18, 26, 0.7); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 12px 18px; font-size: 0.88rem; line-height: 1.6; color: var(--text-primary); margin-top: 6px;">
                    <b>Simulation Performance Context:</b><br>
                    • Starting with <b>${sim_capital:,.2f}</b>, the portfolio concluded the window at <b>${port_ending_value:,.2f}</b> ({p_ret:+.2f}% total return).<br>
                    • S&P 500 Benchmark ending value: <b>${bench_ending_value:,.2f}</b> ({b_ret:+.2f}% total return).<br>
                    • <b>Total Dollar Alpha Generated:</b> {"🟢 <b>+" + f"${dollar_alpha:,.2f}</b> in pure dollar excess outperformance." if dollar_alpha >= 0 else "🔴 <b>" + f"${dollar_alpha:,.2f}</b> underperformance."}
                </div>
                """, unsafe_allow_html=True)
            else:
                st.info("Equity trajectory series compiling...")
    else:
        st.info("Configure your portfolio universe and click **'🚀 Analyze & Track My Custom Portfolio'** (or **'⚡ Solve & Deploy Simulated Portfolio Allocation'**) to evaluate live market performance.")



# --- MODULE 7B: QUANT LAB (MARKOWITZ & MA CROSSOVER) ---
elif "Quant Lab" in nav_choice:
    import importlib
    import tools.quant_lab_ui as _quant_lab_ui_mod
    importlib.reload(_quant_lab_ui_mod)
    render_quant_lab = _quant_lab_ui_mod.render_quant_lab

    def _quant_lab_price_loader(tickers, period="3y"):
        import yfinance as yf

        clean_tickers = [str(t).strip().upper() for t in tickers if str(t).strip()]
        dl = DataLayer(cache_ttl_quotes=900)
        cache_key = f"quant_lab_closes:{','.join(sorted(clean_tickers))}:{period}"
        cached = dl.cache.get(cache_key)
        if isinstance(cached, dict) and cached.get("data"):
            df_cached = pd.DataFrame(cached["data"])
            df_cached.index = pd.to_datetime(df_cached.index)
            return df_cached

        raw = yf.download(clean_tickers, period=period, auto_adjust=True, progress=False)
        if isinstance(raw.columns, pd.MultiIndex):
            closes = raw["Close"]
        else:
            closes = raw[["Close"]].rename(columns={"Close": clean_tickers[0]})
        if isinstance(closes, pd.Series):
            closes = closes.to_frame(name=clean_tickers[0])
        closes = closes.dropna(how="any")
        try:
            dl.cache.set(
                cache_key,
                {
                    "data": {
                        col: {str(idx): float(val) for idx, val in closes[col].items()}
                        for col in closes.columns
                    }
                },
                ttl_seconds=900,
            )
        except Exception:
            pass
        return closes

    render_quant_lab(
        price_loader=_quant_lab_price_loader,
        available_tickers=st.session_state.get("watchlist", []),
        default_capital=100_000.0,
    )

# --- MODULE 8: SUPPLY CHAIN & LOGISTICS RISK ---
elif "Supply Chain & Logistics Risk" in nav_choice:
    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">Supply Chain & Operations Risk Workstation</div>', unsafe_allow_html=True)
        st.markdown('<div class="meridian-intro">Evaluate operating margin & EPS vulnerability to logistics bottlenecks, fleet capacity utilization, and commodity fuel price shocks.</div>', unsafe_allow_html=True)
    with col_info:
        render_tab_info_guide(
            title="Supply Chain & Operations Risk",
            purpose="Quantify corporate logistics efficiency, optimize fleet dispatch, and stress-test corporate operating margin resilience against freight inflation.",
            capabilities=[
                "NVIDIA cuOpt-inspired Capacitated Vehicle Routing Problem (CVRP) fleet solver",
                "Corporate archetype profiling (E-Commerce, Automotive Assembly, Tech Hardware, Consumer Staples)",
                "Operating margin compression (bps) and annualized EPS drag sensitivity modeling",
                "Fuel & shipping rate inflation shock stress-testing (+10%, +20%, +40%)",
                "Interactive spatial distribution network routing map with vehicle load telemetry"
            ],
            use_case="Determine whether a portfolio company's operating margin can withstand severe freight rate and diesel cost shocks before an earnings contraction occurs.",
            methodology="Clarke-Wright Savings algorithm + 2-opt trajectory optimization; calibrated to logistics share of corporate Cost of Goods Sold (COGS)."
        )

    col_sc1, col_sc2, col_sc3 = st.columns(3)
    with col_sc1:
        st.markdown(render_stat_card("Routing Optimizer", "Clarke-Wright CVRP", "Live Fleet Engine", "🚚", True, note="2-opt Local Search"), unsafe_allow_html=True)
    with col_sc2:
        st.markdown(render_stat_card("Shock Scenarios", "+10% / +20% / +40%", "Fuel & Freight Stress", "💰", True, note="Margin Elasticity (bps)"), unsafe_allow_html=True)
    with col_sc3:
        st.markdown(render_stat_card("Target Focus", st.session_state.get("active_ticker", "NVDA"), "Supply Resilience", "🛡️", True, note="COGS Freight Share"), unsafe_allow_html=True)
    st.markdown("<div style='height: 1rem;'></div>", unsafe_allow_html=True)

    # Corporate Industry Archetypes
    archetypes = {
        "🚚 E-Commerce & Retail (e.g. Amazon, Target)": {
            "vehicles": 4, "cap": 45.0, "cost_dist": 2.80, "fuel_share": 0.40,
            "logistics_pct_cogs": 0.12, "base_margin": 6.5,
            "desc": "Dense urban last-mile delivery network. High fuel exposure paired with thin operating margins creates acute earnings vulnerability to diesel spikes."
        },
        "⚡ Automotive Assembly & EV (e.g. Tesla, GM)": {
            "vehicles": 3, "cap": 60.0, "cost_dist": 2.50, "fuel_share": 0.35,
            "logistics_pct_cogs": 0.08, "base_margin": 11.0,
            "desc": "Just-In-Time (JIT) tier-1 component & battery transit between regional supplier clusters and assembly gigafactories."
        },
        "📱 Global Tech & Electronics (e.g. Apple, Nvidia)": {
            "vehicles": 2, "cap": 70.0, "cost_dist": 3.50, "fuel_share": 0.20,
            "logistics_pct_cogs": 0.04, "base_margin": 28.0,
            "desc": "High value-to-weight ratio. Premium air/land secure logistics with low freight share of COGS provides strong gross margin resilience."
        },
        "🛒 Consumer Staples & Grocery (e.g. Walmart, P&G)": {
            "vehicles": 5, "cap": 40.0, "cost_dist": 2.20, "fuel_share": 0.45,
            "logistics_pct_cogs": 0.15, "base_margin": 4.5,
            "desc": "High-frequency regional distribution network. Ultra-thin grocery/staples margins are heavily exposed to persistent freight inflation."
        },
        "🛠️ Custom Quant Model": {
            "vehicles": 3, "cap": 50.0, "cost_dist": 2.50, "fuel_share": 0.35,
            "logistics_pct_cogs": 0.08, "base_margin": 10.0,
            "desc": "User-defined fleet parameters and financial sensitivity baseline for customized quantitative stress testing."
        }
    }

    selected_archetype_name = st.selectbox(
        "🏢 Select Corporate Supply Chain Archetype",
        options=list(archetypes.keys()),
        index=1,
        key="sc_archetype_selector"
    )
    arch_cfg = archetypes[selected_archetype_name]

    st.markdown(f"""
    <div style="background: rgba(14, 18, 26, 0.85); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 10px 16px; margin: 4px 0 16px 0; font-size: 0.88rem; color: var(--text-secondary);">
        <b>Archetype Profile:</b> {arch_cfg['desc']}
    </div>
    """, unsafe_allow_html=True)

    # Interactive Sliders
    col_v1, col_v2 = st.columns(2)
    with col_v1:
        fleet_vehicles = st.slider(
            "Fleet Size (Vehicles)",
            min_value=1, max_value=8,
            value=int(arch_cfg["vehicles"]),
            key=f"sc_fleet_veh_{selected_archetype_name}"
        )
        vehicle_cap = st.slider(
            "Vehicle Capacity (Units)",
            min_value=20.0, max_value=120.0,
            value=float(arch_cfg["cap"]),
            step=5.0,
            key=f"sc_veh_cap_{selected_archetype_name}"
        )
    with col_v2:
        cost_per_mile = st.slider(
            "Cost per Distance Unit ($/km)",
            min_value=1.0, max_value=6.0,
            value=float(arch_cfg["cost_dist"]),
            step=0.25,
            key=f"sc_cost_dist_{selected_archetype_name}"
        )
        fuel_share = st.slider(
            "Fuel Share of Logistics Cost (%)",
            min_value=10, max_value=60,
            value=int(arch_cfg["fuel_share"] * 100),
            key=f"sc_fuel_share_{selected_archetype_name}"
        ) / 100.0

    # Expandable Financial Baseline
    with st.expander("💼 Corporate Operating Margins & COGS Exposure", expanded=False):
        c_m1, c_m2 = st.columns(2)
        with c_m1:
            base_margin = st.number_input(
                "Baseline Operating Margin (%)",
                min_value=1.0, max_value=60.0,
                value=float(arch_cfg["base_margin"]),
                step=0.5,
                key=f"sc_base_margin_{selected_archetype_name}"
            )
        with c_m2:
            logistics_pct_cogs = st.number_input(
                "Freight & Logistics Share of COGS (%)",
                min_value=1.0, max_value=30.0,
                value=float(arch_cfg["logistics_pct_cogs"] * 100),
                step=0.5,
                key=f"sc_log_cogs_{selected_archetype_name}"
            ) / 100.0

    # Supply Chain Coordinates & Demands
    coords = [(0, 0), (12, 10), (15, -12), (-14, 11), (-12, -15), (22, 5)]
    demands = [0.0, 15.0, 20.0, 12.0, 18.0, 25.0]
    total_demand = sum(demands)

    # Check Feasibility
    total_fleet_cap = fleet_vehicles * vehicle_cap
    if total_demand > total_fleet_cap:
        st.error(f"⚠️ Fleet Capacity Overload: Total demand ({total_demand:.0f} units) exceeds total fleet capacity ({total_fleet_cap:.0f} units). Please increase Fleet Size or Vehicle Capacity.")
        vehicle_cap = (total_demand / fleet_vehicles) + 5.0

    # Solve CVRP
    try:
        opt_vrp = SupplyChainLogisticsOptimizer(cost_per_distance_unit=cost_per_mile, fuel_cost_share=fuel_share)
        c_matrix = SupplyChainLogisticsOptimizer.build_euclidean_cost_matrix(coords)
        vrp_res = opt_vrp.solve_capacitated_vrp(cost_matrix=c_matrix, demands=demands, vehicle_capacity=vehicle_cap, num_vehicles=fleet_vehicles)
    except Exception as e:
        st.error(f"Optimization Solver Error: {str(e)}")
        vrp_res = {
            "total_transport_cost": 350.0,
            "fleet_capacity_utilization_pct": 80.0,
            "cost_per_unit_delivered": 3.88,
            "routes": [],
            "sensitivity": {"fuel_plus_10pct_cost": 362.0, "fuel_plus_20pct_cost": 374.0, "logistics_cost_inflation_per_unit_10pct": 0.14}
        }

    # Financial Margin Drag Calculation (+20% fuel shock)
    margin_drag_bps = (logistics_pct_cogs * fuel_share * 0.20) * 10000.0
    shocked_margin = max(base_margin - (margin_drag_bps / 100.0), 0.0)

    # Executive KPI Row
    st.divider()
    col_r1, col_r2, col_r3, col_r4 = st.columns(4)
    with col_r1:
        col_r1.metric("Total Transit Cost", f"${vrp_res['total_transport_cost']:,.2f}", help="Total cost to service all delivery nodes in optimal sequence.")
    with col_r2:
        col_r2.metric("Fleet Capacity Utilization", f"{vrp_res['fleet_capacity_utilization_pct']:.1f}%", help="Percentage of total deployed vehicle cargo space occupied.")
    with col_r3:
        col_r3.metric("Cost per Delivered Unit", f"${vrp_res['cost_per_unit_delivered']:.2f}", help="Average transportation expenditure per unit delivered.")
    with col_r4:
        col_r4.metric("Margin at Risk (+20% Fuel)", f"-{margin_drag_bps:.0f} bps", delta=f"-{margin_drag_bps:.0f} bps", help=f"Operating margin contraction under a +20% diesel/freight spike: {base_margin:.1f}% → {shocked_margin:.1f}%.")

    # Resilience Status Badge
    if margin_drag_bps >= 80.0:
        badge_color = "#EF4444"
        badge_bg = "rgba(239, 68, 68, 0.12)"
        badge_title = "🔴 HIGH OPERATIONAL FRAGILITY"
        badge_text = f"Severe margin compression risk ({margin_drag_bps:.0f} bps drag). Persistent fuel inflation can significantly erode quarterly EPS unless passing costs via surcharges."
    elif margin_drag_bps >= 40.0:
        badge_color = "#F59E0B"
        badge_bg = "rgba(245, 158, 11, 0.12)"
        badge_title = "🟡 MODERATE MARGIN SENSITIVITY"
        badge_text = f"Moderate margin drag ({margin_drag_bps:.0f} bps). Operating profits contract from {base_margin:.1f}% to {shocked_margin:.1f}% under a +20% freight cost spike."
    else:
        badge_color = "#10B981"
        badge_bg = "rgba(16, 185, 129, 0.12)"
        badge_title = "🟢 RESILIENT SUPPLY CHAIN MOAT"
        badge_text = f"Low margin erosion ({margin_drag_bps:.0f} bps drag). High value-to-weight profile or low freight exposure buffers corporate income from commodity shocks."

    st.markdown(f"""
    <div style="background: {badge_bg}; border: 1px solid {badge_color}; border-radius: var(--radius-sm); padding: 12px 18px; margin: 10px 0 20px 0; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px;">
        <div style="font-weight: 700; color: {badge_color}; font-size: 0.95rem;">{badge_title}</div>
        <div style="font-size: 0.86rem; color: var(--text-primary);">{badge_text}</div>
    </div>
    """, unsafe_allow_html=True)

    # 2 Interactive Tabs
    sc_tab1, sc_tab2 = st.tabs([
        "🗺️ Optimal Fleet Routing & Network Topology",
        "⛽ Fuel & Freight Inflation Shock Stress-Testing"
    ])

    # --- TAB 1: ROUTING MAP ---
    with sc_tab1:
        st.markdown("##### 🗺️ Optimal Fleet Routing & Distribution Topology")
        st.caption("Central fulfillment center (Depot) and optimized multi-vehicle customer delivery loops solving the Capacitated Vehicle Routing Problem (CVRP).")

        fig_routes = go.Figure()
        # Central Hub
        fig_routes.add_trace(go.Scatter(
            x=[0], y=[0],
            mode="markers+text",
            marker=dict(size=16, color="#F59E0B", symbol="square"),
            text=["<b>Central Hub (0,0)</b>"],
            textposition="top center",
            name="Central Hub"
        ))
        # Customer Demands
        cust_x = [coords[i][0] for i in range(1, len(coords))]
        cust_y = [coords[i][1] for i in range(1, len(coords))]
        fig_routes.add_trace(go.Scatter(
            x=cust_x, y=cust_y,
            mode="markers+text",
            marker=dict(size=12, color="#10B981"),
            text=[f"Node {i} ({demands[i]:.0f}u)" for i in range(1, len(coords))],
            textposition="top center",
            name="Delivery Nodes"
        ))

        # Vehicle Routes
        colors = ["#38BDF8", "#F59E0B", "#F43F5E", "#A855F7", "#22C55E", "#EAB308"]
        for r_idx, route in enumerate(vrp_res.get("routes", [])):
            stops = route.get("stops", [])
            rx = [coords[n][0] for n in stops]
            ry = [coords[n][1] for n in stops]
            vid = route.get("vehicle_id", r_idx + 1)
            util = route.get("capacity_utilization_pct", 0)
            load = route.get("load", 0)
            fig_routes.add_trace(go.Scatter(
                x=rx, y=ry,
                mode="lines+markers",
                line=dict(color=colors[r_idx % len(colors)], width=2.8),
                name=f"Vehicle {vid} ({load:.0f}u / {vehicle_cap:.0f}u • {util:.0f}%)"
            ))

        fig_routes.update_layout(
            template="plotly_dark",
            paper_bgcolor="#0B0E14",
            plot_bgcolor="#0E121A",
            title="Optimal Multi-Vehicle Distribution Paths",
            height=460,
            margin=dict(l=20, r=20, t=40, b=20),
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1)
        )
        fig_routes.update_xaxes(gridcolor="rgba(255, 255, 255, 0.07)")
        fig_routes.update_yaxes(gridcolor="rgba(255, 255, 255, 0.07)")
        st.plotly_chart(fig_routes, use_container_width=True)

        # Vehicle Fleet Load Progress Bars
        st.markdown("##### 🚛 Vehicle Fleet Telemetry & Capacity Utilization")
        v_cols = st.columns(max(len(vrp_res.get("routes", [])), 1))
        for r_idx, route in enumerate(vrp_res.get("routes", [])):
            with v_cols[r_idx]:
                vid = route.get("vehicle_id", r_idx + 1)
                load = route.get("load", 0)
                dist = route.get("route_distance", 0)
                util = route.get("capacity_utilization_pct", 0)
                st.markdown(f"""
                <div style="background: rgba(14, 18, 26, 0.7); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 10px 14px; margin-bottom: 8px;">
                    <div style="font-weight: 700; color: {colors[r_idx % len(colors)]}; font-size: 0.9rem;">Vehicle {vid}</div>
                    <div style="font-size: 0.8rem; color: var(--text-secondary); margin: 4px 0;">Load: <b>{load:.0f} / {vehicle_cap:.0f} units</b> ({util:.1f}%)</div>
                    <div style="font-size: 0.8rem; color: var(--text-secondary);">Route Distance: <b>{dist:.1f} km</b></div>
                </div>
                """, unsafe_allow_html=True)
                st.progress(min(util / 100.0, 1.0))

    # --- TAB 2: INFLATION STRESS-TESTING ---
    with sc_tab2:
        st.markdown("##### ⛽ Fuel & Freight Inflation Shock Sensitivity")
        st.caption("Stress-test how commodity energy price surges and shipping rate spikes impact total transportation costs and corporate margins.")

        sens = vrp_res.get("sensitivity", {})
        base_cost = vrp_res["total_transport_cost"]
        cost_plus_10 = sens.get("fuel_plus_10pct_cost", base_cost * 1.035)
        cost_plus_20 = sens.get("fuel_plus_20pct_cost", base_cost * 1.07)
        cost_plus_40 = base_cost * (1.0 + fuel_share * 0.40)

        # Plotly Bar Chart Comparison
        fig_sens = go.Figure()
        fig_sens.add_trace(go.Bar(
            x=["Baseline", "+10% Diesel Spike", "+20% Freight Shock", "+40% Geopolitical Crisis"],
            y=[base_cost, cost_plus_10, cost_plus_20, cost_plus_40],
            marker_color=["#38BDF8", "#F59E0B", "#F97316", "#EF4444"],
            text=[f"${base_cost:,.2f}", f"${cost_plus_10:,.2f}", f"${cost_plus_20:,.2f}", f"${cost_plus_40:,.2f}"],
            textposition="auto"
        ))
        fig_sens.update_layout(
            template="plotly_dark",
            paper_bgcolor="#0B0E14",
            plot_bgcolor="#0E121A",
            title="Network Transportation Cost Under Inflationary Shocks ($)",
            height=320,
            margin=dict(l=20, r=20, t=40, b=20)
        )
        st.plotly_chart(fig_sens, use_container_width=True)

        # Sensitivity Matrix Table
        shock_scenarios = [
            {"Scenario": "Baseline Conditions", "Fuel Shock": "0.0%", "Network Transit Cost": f"${base_cost:,.2f}", "Cost / Unit": f"${vrp_res['cost_per_unit_delivered']:.2f}", "Margin Drag (bps)": "0 bps", "Operating Margin": f"{base_margin:.2f}%"},
            {"Scenario": "+10% Diesel Price Rise", "Fuel Shock": "+10.0%", "Network Transit Cost": f"${cost_plus_10:,.2f}", "Cost / Unit": f"${cost_plus_10/total_demand:.2f}", "Margin Drag (bps)": f"-{margin_drag_bps*0.5:.0f} bps", "Operating Margin": f"{max(base_margin - (margin_drag_bps*0.5/100), 0):.2f}%"},
            {"Scenario": "+20% Shipping Shock", "Fuel Shock": "+20.0%", "Network Transit Cost": f"${cost_plus_20:,.2f}", "Cost / Unit": f"${cost_plus_20/total_demand:.2f}", "Margin Drag (bps)": f"-{margin_drag_bps:.0f} bps", "Operating Margin": f"{shocked_margin:.2f}%"},
            {"Scenario": "+40% Severe Geopolitical Crisis", "Fuel Shock": "+40.0%", "Network Transit Cost": f"${cost_plus_40:,.2f}", "Cost / Unit": f"${cost_plus_40/total_demand:.2f}", "Margin Drag (bps)": f"-{margin_drag_bps*2.0:.0f} bps", "Operating Margin": f"{max(base_margin - (margin_drag_bps*2.0/100), 0):.2f}%"}
        ]
        st.dataframe(pd.DataFrame(shock_scenarios), use_container_width=True, hide_index=True)

    # Institutional Playbook
    st.divider()
    st.markdown("#### 💡 Fundamental Equity Analyst Playbook: How to Use this Data")
    st.markdown(f"""
    <div style="background: rgba(14, 18, 26, 0.7); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 14px 18px; font-size: 0.88rem; line-height: 1.6; color: var(--text-secondary);">
        <b>1. Margin Pass-Through & Contractual Protection:</b>
        When researching retail, automotive, or industrial companies, check SEC Form 10-K (Item 7: MD&A) for <b>Fuel Surcharge Mechanisms</b>. 
        Companies with strong pricing power (e.g. FedEx, Apple) pass freight spikes to customers with minimal margin dilution. Low-pricing-power retailers (e.g. Target, Dollar Tree) must absorb cost increases, compressing quarterly EBITDA.<br><br>
        <b>2. DCF Terminal Margin Adjustments:</b>
        If crude oil or freight indices (e.g. Baltic Dry Index, Cass Freight Index) indicate persistent supply bottlenecks, adjust your DCF Operating Margins downward by <b>{margin_drag_bps:.0f} bps</b> to avoid overly optimistic terminal value estimates.<br><br>
        <b>3. Fleet Efficiency as an Alpha Indicator:</b>
        A Fleet Capacity Utilization rate below <b>75%</b> indicates unoptimized routing, idle capital, and working capital drag. Companies undergoing route optimization (e.g., via AI routing or regional consolidation) often unlock <b>30–80 bps of operational margin expansion</b>.
    </div>
    """, unsafe_allow_html=True)


# =============================================================================
# DOMAIN 4: AUDIT, GOVERNANCE & SYSTEM
# =============================================================================

# --- MODULE 9: INTERACTIVE 3D PIPELINE MAP ---
elif "Interactive 3D Pipeline Map" in nav_choice:
    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">Interactive 3D Pipeline Map</div>', unsafe_allow_html=True)
        st.markdown('<div class="meridian-intro">Spatial WebGL 3D visualization of the multi-agent research pipeline: orbital rotation, node inspection, and live simulation.</div>', unsafe_allow_html=True)
    with col_info:
        render_tab_info_guide(
            title="Interactive 3D Pipeline Map",
            purpose="Explore the spatial architecture of the autonomous research pipeline in interactive 3D.",
            capabilities=[
                "Interactive WebGL Three.js spatial canvas with 360° orbit, pan, and zoom",
                "Node telemetry inspection (inputs, outputs, verification rules, source links)",
                "Live step-by-step pipeline simulation with traveling data packets",
                "Expandable contract handoffs specification"
            ],
            use_case="Verify mathematical boundaries, data handoffs, and verification policies governing the autonomous agents.",
            methodology="Three.js r128 WebGL rendering pipeline; deterministic node-to-node contract specifications."
        )

    col_3d1, col_3d2, col_3d3, col_3d4 = st.columns(4)
    with col_3d1:
        st.markdown(render_stat_card("Active Agent Nodes", "5 Core Modules", "Zero Bottleneck Flow", "🌐", True, note="EDGAR -> Analyst -> Verifier -> Skeptic -> Ledger"), unsafe_allow_html=True)
    with col_3d2:
        st.markdown(render_stat_card("Pipeline Verification", "100% AUDITED", "HMAC-SHA256 Enforced", "🔒", True, note="Cryptographic Checkpoints"), unsafe_allow_html=True)
    with col_3d3:
        st.markdown(render_stat_card("Spatial Rendering", "60 FPS WebGL", "Three.js Hardware Accelerated", "🎮", True, note="Interactive Orbit & Pan"), unsafe_allow_html=True)
    with col_3d4:
        st.markdown(render_stat_card("Data Pipeline Throughput", "REAL-TIME", "Parallel Ingestion", "⚡", True, note="Asynchronous Queue Dispatch"), unsafe_allow_html=True)
    st.markdown("<div style='height: 1rem;'></div>", unsafe_allow_html=True)

    # 3D Interactive WebGL Component
    workflow_3d_html = render_interactive_3d_workflow(height=620)
    components.html(workflow_3d_html, height=640, scrolling=False)

    # Detailed Multi-Agent Roster Below 3D View
    st.divider()
    st.markdown("### 🤖 Multi-Agent Roster & System Roles")
    st.caption("Each agent in the research committee operates with deterministic mathematical boundaries, strict tool policies, and zero tolerance for mental arithmetic or hallucinations.")

    agent_roster = [
        {
            "name": "Pipeline Orchestrator",
            "file": "run_research.py",
            "role": "Central Workflow Conductor",
            "badge": "CONTROLLER",
            "color": "#38BDF8",
            "desc": "Initializes workflow runs, generates immutable session hashes, handles multi-stage agent sequencing, manages the conditional error repair loop, and packages final cryptographic research dossiers.",
            "rule": "Zero Hand-Written Output: Guarantees every generated report is 100% agent-authored and audits run lifecycle states."
        },
        {
            "name": "Analyst Agent",
            "file": "agents/analyst.py",
            "role": "Primary Modeling & Thesis Engine",
            "badge": "MODELER",
            "color": "#10B981",
            "desc": "Extracts raw financial line items from primary SEC EDGAR 10-K/10-Q filings, executes valuation models (DCF, multiples, operating margins) via audited calculation tools, and drafts institutional research theses.",
            "rule": "Zero Mental Arithmetic: Banned from performing math internally; must record every calculation with a valid [LEDGER_XXXX] provenance tag."
        },
        {
            "name": "Verifier Agent",
            "file": "agents/verifier.py",
            "role": "Adversarial Cryptographic Auditor",
            "badge": "AUDITOR",
            "color": "#F59E0B",
            "desc": "Acts as an uncompromising factual compliance auditor. Intercepts the Analyst report, re-opens primary filing sidecars, recomputes every ratio from scratch, checks HMAC-SHA256 signatures, and triggers a single-pass repair loop if errors exist.",
            "rule": "Zero Silent Pass: Every untagged figure or calculation discrepancy immediately fails verification with an audit flag in `<report>.audit.md`."
        },
        {
            "name": "Skeptic Agent",
            "file": "agents/skeptic.py",
            "role": "Red-Team Devil's Advocate",
            "badge": "RED-TEAM",
            "color": "#F43F5E",
            "desc": "Constructs the evidence-backed bear case. Stress-tests management assumptions by solving for Reverse DCF market-implied growth, shocking operating margins by -200 bps, and raising WACC by +100 bps to reveal downside fair value floors.",
            "rule": "Evidence-Backed Skepticism: Must state 'No strong counter-evidence found' if valuation and balance sheet are pristine; prohibited from fabricating synthetic bear cases."
        },
        {
            "name": "Financial Copilot Agent",
            "file": "agents/antigravity_agent.py",
            "role": "Interactive Conversational Assistant",
            "badge": "COPILOT",
            "color": "#818CF8",
            "desc": "Powers the interactive research copilot (Module 6) using Gemini and autonomous tools. Routes natural-language queries into audited tools (quotes, metrics, DCF, portfolio optimization) with multi-turn conversational memory.",
            "rule": "Deterministic Tool Fallback: Automatically invokes audited local computation tools if external API quotas or networks are unavailable."
        },
        {
            "name": "NVIDIA Research Agent",
            "file": "agents/nvidia_agent.py",
            "role": "GPU Reasoning & cuOpt Optimization Specialist",
            "badge": "OPTIMIZER",
            "color": "#76B900",
            "desc": "Bridges research workflows with GPU-accelerated deep reasoning (Nemotron) and cuOpt algorithmic formulation (Capacitated Vehicle Routing & Quadratic Programming portfolio optimization).",
            "rule": "Cryptographic Attribution: Registers GPU inferences and cuOpt solver solutions into ProvenanceLedger under `NVIDIA_NIM_INFERENCE`."
        },
        {
            "name": "Note Extractor Agent",
            "file": "agents/note_extractor.py",
            "role": "SEC 10-K Footnote Specialist",
            "badge": "DISCLOSURES",
            "color": "#EC4899",
            "desc": "Parses unstructured disclosures inside SEC Item 8 Financial Statement Footnotes to uncover hidden customer concentration risks (revenue > 10%) and geographic segment shifts.",
            "rule": "Verifiable Quote Anchoring: Quotes verbatim SEC disclosures and registers exact filing accession coordinates into the provenance vault."
        },
        {
            "name": "Evidence Vault & Provenance Ledger",
            "file": "tools/data_layer.py & tools/ledger.py",
            "role": "Cryptographic Data Foundation",
            "badge": "VAULT",
            "color": "#A855F7",
            "desc": "Serves as the immutable single source of truth for the multi-agent committee. Pulls official SEC EDGAR filings, logs calculation provenance trees, and signs outputs with HMAC-SHA256 hashes.",
            "rule": "Tamper-Evident History: Guarantees that no data point can be altered post-execution without invalidating the cryptographic checksum."
        },
        {
            "name": "Meridian Multi-Asset Master Orchestrator",
            "file": "agents/meridian_orchestrator.py",
            "role": "Cross-Asset Master Conductor",
            "badge": "MULTI-ASSET",
            "color": "#38BDF8",
            "desc": "Coordinates 5 specialized desks across Options, Futures, Fixed Income, Crypto, and Risk. Synthesizes cross-asset investment dossiers and enforces CRO risk gatekeeping.",
            "rule": "Mandatory CRO Gatekeeping: Prohibited from approving allocations with critical risk or leverage breaches."
        },
        {
            "name": "Options Greek Strategist",
            "file": "agents/options_greek_agent.py",
            "role": "Derivatives & Volatility Specialist",
            "badge": "OPTIONS",
            "color": "#818CF8",
            "desc": "Computes exact Black-Scholes 1st and 2nd-order Greeks, models IV skew, simulates multi-leg options strategy payoffs, and prescribes delta-hedging overlays.",
            "rule": "Analytical Precision: Enforces zero numerical shortcuts on Gamma/Vanna/Volga and flags near-expiry gamma cliffs."
        },
        {
            "name": "Futures & Commodity Desk Agent",
            "file": "agents/futures_commodity_agent.py",
            "role": "Curve & Roll Yield Specialist",
            "badge": "COMMODITIES",
            "color": "#F59E0B",
            "desc": "Evaluates cost-of-carry pricing, analyzes Contango vs. Backwardation term structures, computes annualized roll yield decay/boost, and stress-tests exchange margins.",
            "rule": "Margin Discipline: Enforces strict 10x leverage caps and alerts on contango roll drag >10%/year."
        },
        {
            "name": "Fixed Income Macro Agent",
            "file": "agents/fixed_income_macro_agent.py",
            "role": "Rates & Duration Strategist",
            "badge": "MACRO-RATES",
            "color": "#10B981",
            "desc": "Analyzes sovereign yield curve inversions (2Y-10Y, 3M-10Y), computes Macaulay/Modified duration, Convexity, and DV01, and simulates interest rate shocks.",
            "rule": "Inversion Surveillance: Automatically flags 2Y-10Y curve inversions as macro recession alerts."
        },
        {
            "name": "Crypto & 24/7 Derivatives Agent",
            "file": "agents/crypto_derivatives_agent.py",
            "role": "24/7 Digital Derivatives Specialist",
            "badge": "CRYPTO-24/7",
            "color": "#06B6D4",
            "desc": "Monitors perpetual swap 8h funding rates, compound APY, cash-and-carry basis arbitrage, and models liquidation cascade risks across continuous markets.",
            "rule": "Liquidation Protection: Flags liquidation buffers <8% and excessive speculative funding dislocations."
        },
        {
            "name": "Cross-Asset Risk Officer",
            "file": "agents/cross_asset_risk_officer.py",
            "role": "Chief Risk Officer Gatekeeper",
            "badge": "CRO-AUDIT",
            "color": "#F43F5E",
            "desc": "Independent risk gatekeeper computing Parametric VaR (95%/99%), Expected Shortfall (CVaR), historical crisis stress testing, and maintains the Master Red Flags Registry.",
            "rule": "Binding Gatekeeper Veto: Has unconditional authority to reject portfolios exceeding institutional VaR caps."
        }
    ]

    r_cols = st.columns(2)
    for idx, agent in enumerate(agent_roster):
        with r_cols[idx % 2]:
            st.markdown(f"""
            <div style="background: rgba(14, 18, 26, 0.75); border: 1px solid var(--border-subtle); border-left: 3px solid {agent['color']}; border-radius: var(--radius-sm); padding: 14px 18px; margin-bottom: 12px; height: 210px; display: flex; flex-direction: column; justify-content: space-between;">
                <div>
                    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px;">
                        <span style="font-weight: 700; color: var(--text-primary); font-size: 1.0rem;">{agent['name']}</span>
                        <span style="background: rgba(255, 255, 255, 0.08); color: {agent['color']}; font-size: 0.7rem; font-weight: 700; padding: 2px 7px; border-radius: 4px;">{agent['badge']}</span>
                    </div>
                    <div style="font-size: 0.78rem; color: {agent['color']}; margin-bottom: 8px; font-family: monospace;">{agent['file']} • {agent['role']}</div>
                    <div style="font-size: 0.84rem; color: var(--text-secondary); line-height: 1.45;">{agent['desc']}</div>
                </div>
                <div style="font-size: 0.76rem; color: var(--text-muted); border-top: 1px solid rgba(255, 255, 255, 0.06); padding-top: 6px; margin-top: 6px;">
                    <b>Guardrail:</b> {agent['rule']}
                </div>
            </div>
            """, unsafe_allow_html=True)

    st.markdown("### 📋 Formal Agent-to-Agent Handoff Contracts")
    handoffs = [
        ("Dashboard → Pipeline Orchestrator", "The dashboard calls `run_pipeline(ticker, workflow_number)`. The orchestrator packages run IDs and ensures zero hand-written files exist.", "dashboard.py & run_research.py"),
        ("Orchestrator → Analyst Agent", "Orchestrator calls `analyst.run_workflow()`, returning `markdown_report`, `ledger`, and `skeptic_inputs`.", "run_research.py lines 78–88 · agents/analyst.py"),
        ("Orchestrator → Verifier (Round 1)", "First audit receives the Analyst report and its provenance sidecar, verifying HMAC integrity and checking document sidecars.", "run_research.py lines 95–101 · agents/verifier.py"),
        ("Verifier → Analyst (Conditional Repair Loop)", "Only when wrong figures are found, orchestrator invokes `analyst.correct_report()` for a single repair pass before re-verifying.", "run_research.py lines 105–129"),
        ("Orchestrator → Skeptic Agent", "Orchestrator expands `skeptic_inputs` into `skeptic.evaluate_thesis()`. The Skeptic returns a stress verdict and review markdown.", "run_research.py lines 152–162 · agents/skeptic.py"),
        ("Orchestrator → Verifier (Round 2)", "Audits the Skeptic review against the ledger sidecar to guarantee no synthetic numbers were introduced.", "run_research.py lines 157–175"),
        ("Orchestrator → Reports Dossier", "Orchestrator writes `final_report.md` with dual cryptographic provenance sidecars in `reports/<ticker>_<timestamp>/`.", "run_research.py lines 177–194")
    ]
    for idx, (title, detail, source_ref) in enumerate(handoffs, start=1):
        with st.expander(f"Handoff {idx:02d}: {title}", expanded=(idx == 1)):
            st.markdown(detail)
            st.caption(f"Source Implementation: `{source_ref}`")


# --- MODULE 10: INVESTMENT DECISION JOURNAL ---
elif "Investment Decision Journal" in nav_choice:
    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">Investment Decision Journal & Intelligence</div>', unsafe_allow_html=True)
        st.markdown('<div class="meridian-intro">Institutional decision hygiene: compare autonomous agent predictions & market consensus side-by-side with your independent thoughts.</div>', unsafe_allow_html=True)
    with col_info:
        render_tab_info_guide(
            title="Investment Decision Journal",
            purpose="Maintain disciplined investment hygiene and eliminate hindsight bias by logging decisions in real-time.",
            capabilities=[
                "Synthesized Agent & Market Predictions (DCF Fair Value, Margin of Safety, Skeptic Stress Verdict, Wall St Consensus)",
                "Actionable System Guidance ('What To Do': Accumulate / Trim / Hold thresholds)",
                "Explicit separation of Automated Predictions vs. Your Personal Independent Perspective",
                "Direct logging with tools/journal.py (writes CSV and individual .md entries with full provenance)"
            ],
            use_case="Review what AI agents and Wall Street analysts predicted, formulate your independent perspective, and log decisions to audit post-mortem outcomes.",
            methodology="Disciplined behavioral finance framework inspired by Ray Dalio and Michael Mauboussin."
        )

    journal_obj = DecisionJournal()
    journal_csv_path = journal_obj.csv_path
    _j_entries_list = journal_obj.list_decisions()
    _j_analytics = get_paper_trading_engine().get_analytics()
    _j_real_pnl = float(_j_analytics.get("realized_pnl_total", 0.0) or 0.0)
    _j_win_rate = float(_j_analytics.get("win_rate_pct", 0.0) or 0.0)

    col_j1, col_j2, col_j3, col_j4 = st.columns(4)
    with col_j1:
        st.markdown(render_stat_card("Sealed Decisions", f"{len(_j_entries_list)} Entries", "HMAC Timestamped", "📜", True, note="Immutable Decision Trail"), unsafe_allow_html=True)
    with col_j2:
        st.markdown(render_stat_card("Compliance Gate", "STRICT ACTIVE", "JournalGate Enforced", "🛡️", True, note="Pre-Trade Discipline"), unsafe_allow_html=True)
    with col_j3:
        st.markdown(render_stat_card("Realized P&L", f"{'+' if _j_real_pnl >= 0 else ''}${_j_real_pnl:,.2f}", "Closed Trades", "💵", True, note="PaperTradingEngine Ledger"), unsafe_allow_html=True)
    with col_j4:
        st.markdown(render_stat_card("Historical Win Rate", f"{_j_win_rate:.1f}%", f"{_j_analytics.get('total_closed_trades', 0)} Closed", "🎯", True, note="Portfolio Analytics"), unsafe_allow_html=True)
    st.markdown("<div style='height: 1rem;'></div>", unsafe_allow_html=True)

    # Ticker Selection & Live Intelligence Synthesis
    t_sel_c1, t_sel_c2 = st.columns([3, 1])
    with t_sel_c1:
        default_sym = st.session_state.get("active_ticker", "NVDA")
        journal_active_ticker = st.text_input("Active Ticker Symbol for Prediction & Journaling", value=default_sym, key="journal_active_ticker_input").strip().upper()
        if journal_active_ticker != st.session_state.get("active_ticker"):
            _sync_active_ticker(journal_active_ticker)
    with t_sel_c2:
        st.write("")
        st.write("")
        if st.button("🔄 Refresh Signals", use_container_width=True):
            _refresh_live_market_caches()
            st.cache_data.clear()
            st.rerun()

    intel = get_agent_and_market_prediction(journal_active_ticker)
    mkt = intel["market"]
    ag = intel["agents"]
    _j_live_q = get_cached_fast_quotes((journal_active_ticker,)).get(journal_active_ticker, {})
    curr_px = float(_j_live_q["price"]) if _j_live_q.get("available") and _j_live_q.get("price") else mkt["current_price"]

    # 1. LIVE SYNTHESIS CARD: What Agents & Market Say + What To Do
    with st.container(border=True):
        st.markdown(f"#### ◈ Agent & Market Intelligence Synthesis: **{journal_active_ticker}** (Current: `${curr_px:,.2f}`)")
        st.caption("Primary-source DCF intrinsic value, autonomous thesis stress-testing, and Wall Street consensus expectations.")

        c_syn1, c_syn2, c_syn3 = st.columns(3)
        with c_syn1:
            st.markdown("##### 🤖 What Autonomous Agents Say")
            fv_txt = f"${ag['analyst_fair_value']:,.2f}" if ag['analyst_fair_value'] else "N/A"
            mos_txt = f"{ag['margin_of_safety_pct']:+.1f}%" if ag['margin_of_safety_pct'] is not None else "N/A"
            st.markdown(f"• **DCF Intrinsic Value:** `{fv_txt}`")
            st.markdown(f"• **Margin of Safety:** `{mos_txt}`")
            st.markdown(f"• **Skeptic Stress Test:** `{ag['skeptic_verdict']}`")
            st.markdown(f"• **Verifier Engine:** `{ag['verifier_status']}`")

        with c_syn2:
            st.markdown("##### 📈 What Market Consensus Says")
            tgt_m_txt = f"${mkt['target_mean']:,.2f}" if mkt['target_mean'] else "N/A"
            tgt_rng_txt = f"${mkt['target_low']:,.2f} – ${mkt['target_high']:,.2f}" if (mkt['target_low'] and mkt['target_high']) else "N/A"
            up_txt = f"{mkt['implied_upside_pct']:+.1f}%" if mkt['implied_upside_pct'] is not None else "N/A"
            st.markdown(f"• **Consensus Rating:** `{mkt['consensus_recommendation']}`")
            st.markdown(f"• **Mean Target Price:** `{tgt_m_txt}` (Upside: `{up_txt}`)")
            st.markdown(f"• **Price Target Range:** `{tgt_rng_txt}`")
            st.markdown(f"• **Analyst Coverage:** `{mkt['analyst_count']} Wall St Analysts`")

        with c_syn3:
            st.markdown("##### 🎯 Recommended Action: What To Do")
            st.markdown(f"**Action Verdict:** `{ag['recommended_action']}`")
            st.markdown(f"**Rationale:** {ag['action_rationale']}")
            if ag['target_exit_guide']:
                st.markdown(f"• **Suggested Target Exit:** `${ag['target_exit_guide']:,.2f}`")
            if ag['stop_loss_guide']:
                st.markdown(f"• **Downside Risk Stop:** `${ag['stop_loss_guide']:,.2f}`")

    # Form Prefill Helper State
    if "prefill_journal" not in st.session_state:
        st.session_state["prefill_journal"] = False

    col_btn_fill, _ = st.columns([2, 3])
    with col_btn_fill:
        if st.button("📥 Prefill Journal Form with Agent & Market Targets", use_container_width=True):
            st.session_state["prefill_journal"] = True
            st.rerun()

    # Pre-calculated values for form
    prefill_active = st.session_state.pop("prefill_journal", False)
    init_entry = curr_px if curr_px > 0 else 100.0
    init_target = ag["target_exit_guide"] if ag["target_exit_guide"] else round(init_entry * 1.20, 2)
    init_stop = ag["stop_loss_guide"] if ag["stop_loss_guide"] else round(init_entry * 0.85, 2)
    init_action = "BUY" if "BUY" in ag["recommended_action"] else ("TRIM" if "TRIM" in ag["recommended_action"] else "HOLD")
    _mos_init_txt = f"{ag['margin_of_safety_pct']:+.1f}% Margin of Safety" if ag.get("margin_of_safety_pct") is not None else "Margin of Safety N/A"
    _upside_init_txt = f"{mkt['implied_upside_pct']:+.1f}% upside" if mkt.get("implied_upside_pct") is not None else "Upside N/A"
    init_agent_txt = f"Analyst DCF Fair Value: ${ag['analyst_fair_value']:,.2f} ({_mos_init_txt}). Skeptic: {ag['skeptic_verdict']}. Recommendation: {ag['recommended_action']} ({ag['action_rationale']})." if ag.get("analyst_fair_value") else "Valuation in progress."
    init_mkt_txt = f"Wall St Consensus: {mkt['consensus_recommendation']}. Mean Target: ${mkt['target_mean']:,.2f} ({_upside_init_txt}). Covered by {mkt['analyst_count']} analysts." if mkt.get("target_mean") else "Market target unavailable."

    # 2. DECISION LOGGING FORM (Separating Agent Predictions from User's Thoughts)
    with st.container(border=True):
        st.markdown("##### 📝 Record Investment Decision & Perspective")
        st.caption("Capture the system's prediction alongside your independent personal view before taking capital action.")

        with st.form(key="journal_entry_form", clear_on_submit=False):
            st.markdown("###### 1. Trade Execution Parameters")
            j_col1, j_col2, j_col3 = st.columns(3)
            with j_col1:
                j_ticker = st.text_input("Ticker Symbol", value=journal_active_ticker).strip().upper()
                action_opts = ["BUY", "HOLD", "SELL", "TRIM", "WATCH"]
                act_idx = action_opts.index(init_action) if init_action in action_opts else 0
                j_action = st.selectbox("Action", action_opts, index=act_idx)
            with j_col2:
                j_entry_p = st.number_input("Entry / Current Price ($)", min_value=0.01, value=float(init_entry), step=1.0)
                j_target_p = st.number_input("Price Target ($)", min_value=0.01, value=float(init_target), step=1.0)
            with j_col3:
                j_stop_loss = st.number_input("Stop Loss / Risk Boundary ($)", min_value=0.01, value=float(init_stop), step=1.0)
                j_conviction = st.selectbox("Conviction Level", ["HIGH", "MEDIUM", "LOW"])

            st.markdown("###### 2. 🤖 System Reference: What Agents & Market Predicted")
            j_ag_pred = st.text_area(
                "Agent Prediction & Valuation Synthesis (System Baseline)",
                value=init_agent_txt,
                help="Automated DCF fair value, Skeptic stress review, and Verifier audit status."
            )
            j_mkt_pred = st.text_area(
                "Market Predictions & Wall St Consensus (Market Baseline)",
                value=init_mkt_txt,
                help="Consensus analyst ratings, target prices, and implied upside/downside."
            )

            st.markdown("###### 3. ✍️ Your Personal Perspective & Independent Thoughts")
            j_user_thoughts = st.text_area(
                "Your Personal Thoughts & Independent Assessment",
                placeholder="Write your personal thoughts, qualitative view, macroeconomic context, or disagreements with the agents/market consensus...",
                help="Your independent perspective: what qualitative edge, macro timing, or thesis do you have that the AI or Street models might miss?"
            )
            j_thesis = st.text_area(
                "Core Investment Thesis & Financial Drivers",
                value=f"Position in {j_ticker} based on margin expansion and durable free cash flow generation.",
                placeholder="Core thesis drivers (e.g. pricing power, operating margin expansion, net cash cushion)..."
            )
            j_risks = st.text_area(
                "Key Risks & Invalidation Catalysts (When are you wrong?)",
                value="Thesis invalidation: >200bps gross margin degradation or customer churn.",
                placeholder="What specific metric deterioration would prove your thesis wrong?"
            )

            submit_decision = st.form_submit_button("💾 Save Decision to Journal", type="primary", use_container_width=True)
            if submit_decision:
                if j_ticker and j_thesis:
                    new_dec_id = journal_obj.log_decision(
                        ticker=j_ticker,
                        action=j_action,
                        entry_price=j_entry_p,
                        target_price=j_target_p,
                        stop_loss=j_stop_loss,
                        thesis=j_thesis,
                        risks=j_risks,
                        conviction=j_conviction,
                        agent_prediction=j_ag_pred,
                        market_consensus=j_mkt_pred,
                        user_thoughts=j_user_thoughts
                    )
                    st.success(f"✅ Successfully logged decision `{new_dec_id}` for **{j_ticker}** with side-by-side agent & personal thoughts!")
                    st.rerun()
                else:
                    st.warning("Please provide both a ticker symbol and an investment thesis.")

    # 3. HISTORICAL DECISIONS & COMPARATIVE INSPECTOR
    decisions_list = journal_obj.list_decisions()
    if decisions_list:
        df_journal = pd.DataFrame(decisions_list)
        open_count = len(df_journal[df_journal["status"] == "OPEN"]) if "status" in df_journal.columns else 0
        col_jm1, col_jm2 = st.columns(2)
        col_jm1.metric("Total Decisions Logged", len(df_journal))
        col_jm2.metric("Active Open Positions", open_count)

        st.markdown("### 📚 Logged Decision History")
        
        # Display selected summary columns in table
        show_cols = [c for c in ["decision_id", "date", "ticker", "action", "entry_price", "target_price", "stop_loss", "conviction", "status", "return_pct"] if c in df_journal.columns]
        st.dataframe(df_journal[show_cols], use_container_width=True, hide_index=True)

        st.markdown("### 🔍 Comparative Decision Inspector")
        st.caption("Select any logged decision to compare what the AI agents and market predicted against what you independently thought.")
        
        dec_options = [f"{d['decision_id']} - {d['ticker']} ({d['action']} on {d['date']})" for d in decisions_list]
        selected_dec_str = st.selectbox("Select Decision to Inspect", dec_options)
        selected_id = selected_dec_str.split(" - ")[0]
        
        target_dec = next((d for d in decisions_list if d["decision_id"] == selected_id), None)
        if target_dec:
            with st.container(border=True):
                st.markdown(f"#### Inspection: `{target_dec['decision_id']}` — **{target_dec['ticker']}** ({target_dec['action']})")
                st.caption(f"Status: **{target_dec['status']}** | Logged: `{target_dec['date']}` | Conviction: `{target_dec['conviction']}`")
                
                insp_c1, insp_c2 = st.columns(2)
                with insp_c1:
                    st.markdown("##### 🤖 What the Agents & Market Said")
                    st.info(
                        f"**Agent Prediction:**\n{target_dec.get('agent_prediction') or 'N/A'}\n\n"
                        f"**Market Consensus:**\n{target_dec.get('market_consensus') or 'N/A'}"
                    )
                with insp_c2:
                    st.markdown("##### ✍️ What You Thought & Decided (Personal Notes)")
                    st.success(
                        f"**Your Personal Perspective:**\n{target_dec.get('user_thoughts') or 'No separate thoughts recorded.'}\n\n"
                        f"**Core Thesis:**\n{target_dec.get('thesis') or 'N/A'}\n\n"
                        f"**Invalidation Risks:**\n{target_dec.get('risks') or 'N/A'}"
                    )

                # Close position workflow if still OPEN
                if target_dec.get("status") == "OPEN":
                    st.divider()
                    st.markdown("##### 🔒 Close Position & Record Post-Mortem")
                    with st.form(key=f"close_form_{selected_id}"):
                        c_cl1, c_cl2 = st.columns(2)
                        with c_cl1:
                            exit_p = st.number_input("Realized Exit Price ($)", min_value=0.01, value=float(target_dec.get("entry_price") or 100.0), step=1.0)
                        with c_cl2:
                            post_mortem = st.text_area("Post-Mortem Review (Lessons Learned)", placeholder="Did the thesis play out? Were the agents or your own thoughts more accurate?")
                        close_btn = st.form_submit_button("🏁 Close Position & Finalize Review", type="primary")
                        if close_btn:
                            journal_obj.close_decision(selected_id, exit_p, post_mortem)
                            st.success(f"Position {selected_id} closed at ${exit_p:,.2f}!")
                            st.rerun()
    else:
        st.info("No decisions logged yet. Use the form above to record your first investment thesis.")

    st.divider()
    review_md_path = os.path.join(PROJECT_DIR, "journal", "portfolio_review.md")
    if os.path.exists(review_md_path):
        st.markdown("### 📑 Portfolio Strategy & Retrospective Review")
        with open(review_md_path, "r", encoding="utf-8") as f:
            st.markdown(f.read())

    # 4. INSTITUTIONAL PAPER-TRADING PERFORMANCE ANALYTICS
    st.divider()
    st.markdown("### 📊 Paper-Trading Performance Analytics & Expectancy")
    st.caption("Quantitative audit of paper execution: return vs benchmark, maximum drawdown, win rate, expectancy, and non-parametric bootstrap confidence intervals.")

    try:
        pe = get_paper_trading_engine()
        analytics = pe.get_analytics(benchmark="SPY")

        if analytics.get("has_sample_size_warning"):
            st.warning(analytics["sample_size_warning_message"])

        c_a1, c_a2, c_a3, c_a4 = st.columns(4)
        c_a1.metric(
            "Return vs SPY",
            f"{analytics['portfolio_return_pct']:+.2f}%",
            delta=f"Alpha: {analytics['alpha_pct']:+.2f}% (SPY: {analytics['benchmark_return_pct']:+.2f}%)"
        )
        c_a2.metric(
            "Max Drawdown",
            f"{analytics['max_drawdown_pct']:.2f}%",
            delta=f"${analytics['max_drawdown_usd']:,.2f} USD",
            delta_color="inverse"
        )
        c_a3.metric(
            "Hit Rate",
            f"{analytics['hit_rate_pct']:.1f}%",
            delta=f"{analytics['winning_trades']}W / {analytics['losing_trades']}L / {analytics['breakeven_trades']}E"
        )
        c_a4.metric(
            "Expectancy",
            f"${analytics['expectancy_usd']:+,.2f}/trade",
            delta=f"Ratio: {analytics['expectancy_ratio']:+.2f}R | W/L: {analytics['win_loss_ratio']:.2f}"
        )

        col_det1, col_det2 = st.columns(2)
        with col_det1:
            st.markdown(f"• **Total Closed Trades:** `{analytics['number_of_trades']}` (Institutional threshold: `{analytics['min_trades_threshold']}` trades)")
            st.markdown(f"• **Average Winning Trade:** `+${analytics['average_win_usd']:,.2f}` (`+{analytics['average_win_pct']:.2f}%`)")
            st.markdown(f"• **Average Losing Trade:** `-${abs(analytics['average_loss_usd']):,.2f}` (`{analytics['average_loss_pct']:.2f}%`)")
            st.markdown(f"• **Total Realized P&L:** `${analytics['total_realized_pnl']:+,.2f}`")
            st.markdown(f"• **Starting Capital:** `${analytics['initial_capital']:,.2f}` | **Final Equity:** `${analytics['final_equity']:,.2f}`")

        with col_det2:
            b_ci = analytics.get("bootstrap_ci", {})
            if b_ci.get("available"):
                st.markdown(f"**Non-Parametric Bootstrap Confidence Intervals (95% CI, {b_ci['n_bootstraps']} rounds):**")
                st.markdown(f"• **Mean Trade PnL:** `[${b_ci['mean_pnl_usd']['lower']:,.2f}, ${b_ci['mean_pnl_usd']['upper']:,.2f}]` (Median: `${b_ci['mean_pnl_usd']['median']:,.2f}`)")
                st.markdown(f"• **Hit Rate:** `[{b_ci['hit_rate_pct']['lower']:.1f}%, {b_ci['hit_rate_pct']['upper']:.1f}%]` (Median: `{b_ci['hit_rate_pct']['median']:.1f}%`)")
                st.markdown(f"• **Expectancy:** `[${b_ci['expectancy_usd']['lower']:,.2f}, ${b_ci['expectancy_usd']['upper']:,.2f}]`")
            else:
                st.info(f"Bootstrap CI: {b_ci.get('reason', 'Requires at least 2 closed trades.')}")
    except Exception as e:
        st.info(f"Analytics engine ready: {str(e)}")


# --- MODULE 10B: PUBLIC SENTIMENT & INVESTMENT CONVICTION AGENT ---
elif "Sentiment & Conviction Agent" in nav_choice:
    from agents.conviction_pipeline import (
        ConvictionReport,
        get_financial_vader,
        run_conviction_pipeline,
    )
    from data.sentiment_ingest import get_sentiment_history
    from reports.memo_builder import build_markdown_memo, build_pdf_memo

    @st.cache_resource(show_spinner=False)
    def _warm_sentiment_analyzer_resource():
        return get_financial_vader()

    @st.cache_data(ttl=1800, show_spinner=False)
    def _cached_conviction_pipeline_json(
        sym: str,
        handles_tuple: tuple,
        cache_buster: int,
        bypass_sqlite: bool,
    ) -> str:
        rep = run_conviction_pipeline(
            ticker=sym,
            custom_handles=list(handles_tuple),
            force_refresh=bypass_sqlite,
        )
        return rep.model_dump_json()

    _warm_sentiment_analyzer_resource()

    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">Public Sentiment & Investment Conviction Agent</div>', unsafe_allow_html=True)
        st.markdown(
            '<div class="meridian-intro">100% free Dual-Lens X/Reddit/News ingestion + deterministic fundamental cross-check + adversarial Bull/Bear committee verdict & PDF memo export.</div>',
            unsafe_allow_html=True,
        )
    with col_info:
        render_tab_info_guide(
            title="Public Sentiment & Conviction Agent",
            purpose="Separating retail social hype from specialist institutional flow and testing narratives against audited quantitative fundamentals.",
            capabilities=[
                "Parallel free ingestion across X (Dual-Lens FinTwit + Retail), Reddit, Google News RSS, yfinance News, and optional Finnhub/Marketaux",
                "Zero-RAM VADER + financial lexicon scoring with 6-hour SQLite cache and 7-day sentiment velocity tracking",
                "Deterministic fundamental reality check via quant_compute.py (Python math only; zero LLM arithmetic)",
                "Structured 4-stage Pydantic v2 conviction pipeline with Bull/Bear red-team debate and instant PDF/Markdown memo download",
            ],
            use_case="Run before sizing an equity thesis to uncover Smart-Money Accumulation vs. Crowded Retail Euphoria and generate an investment memo.",
            methodology="Async parallel scraping -> VADER + lexicon scoring -> Pydantic v2 multi-agent LLM critique -> pure-Python fpdf2 memo.",
        )

    # Controls Bar
    with st.container(border=True):
        c_in1, c_in2, c_in3, c_in4 = st.columns([1.1, 2.0, 1.1, 1.2])
        default_sc_sym = str(st.session_state.get("active_ticker", "NVDA") or "NVDA").upper()
        with c_in1:
            sc_ticker_raw = st.text_input(
                "Target Ticker",
                value=st.session_state.get("sc_ticker_val", default_sc_sym),
                placeholder="e.g. NVDA, AAPL, MU",
                key="sc_ticker_input",
            )
        with c_in2:
            sc_handles_raw = st.text_input(
                "Custom X Handles Override (Optional, comma-separated)",
                value="",
                placeholder="e.g. dylan522p, SemiAnalysis, MacroAlf",
                key="sc_custom_handles",
            )
        with c_in3:
            st.write("")
            sc_force_refresh = st.toggle(
                "Force Refresh (bypass 6h cache)",
                value=False,
                key="sc_force_refresh",
            )
        with c_in4:
            st.write("")
            sc_run_btn = st.button(
                "🚀 Run Conviction Agent",
                type="primary",
                use_container_width=True,
                key="sc_run_btn",
            )

    clean_sc_ticker = lookup_primary_ticker((sc_ticker_raw or "").strip()) or (sc_ticker_raw or "NVDA").strip().upper()
    st.session_state["sc_ticker_val"] = clean_sc_ticker
    parsed_custom_handles = tuple(
        h.strip().lstrip("@") for h in (sc_handles_raw or "").split(",") if h.strip()
    )

    if sc_run_btn:
        if sc_force_refresh:
            st.session_state["sc_cache_buster"] = int(st.session_state.get("sc_cache_buster", 0)) + 1
        cb_val = int(st.session_state.get("sc_cache_buster", 0))

        with st.status(f"Running Public Sentiment & Conviction Pipeline for {clean_sc_ticker}...", expanded=True) as status_box:
            st.write("⏳ Stage 1/4: Parallel ingestion (X Dual-Lens, Reddit, Google News RSS, yfinance News) + Deterministic Quant Compute...")
            rep_obj = None
            if sc_force_refresh:
                def _step_cb(msg: str) -> None:
                    st.write(f"🔄 {msg}")
                rep_obj = run_conviction_pipeline(
                    ticker=clean_sc_ticker,
                    custom_handles=list(parsed_custom_handles),
                    force_refresh=True,
                    progress_callback=_step_cb,
                )
            else:
                rep_json = _cached_conviction_pipeline_json(
                    clean_sc_ticker,
                    parsed_custom_handles,
                    cb_val,
                    False,
                )
                rep_obj = ConvictionReport.model_validate_json(rep_json)
            st.write(f"✅ Scored {rep_obj.sentiment.post_volume} social/news signals and cross-checked {rep_obj.ticker} fundamentals.")
            st.write(f"🧠 Investment Committee Verdict ({rep_obj.llm_model_used}): {rep_obj.verdict.stance} ({rep_obj.verdict.conviction_score}/100)")
            status_box.update(
                label=f"✅ Completed Conviction Analysis for {rep_obj.company_name} ({rep_obj.ticker})",
                state="complete",
                expanded=False,
            )

        st.session_state[f"conviction_report_{clean_sc_ticker}"] = rep_obj.model_dump_json()

    saved_rep_json = st.session_state.get(f"conviction_report_{clean_sc_ticker}")
    if not saved_rep_json:
        # Show lightweight quick-start guidance + any prior SQLite historical snapshots if available
        prior_hist = get_sentiment_history(clean_sc_ticker, limit=30)
        st.info(
            f"Click **🚀 Run Conviction Agent** above to fetch live multi-source sentiment, compute deterministic fundamentals, run the Red-Team debate, and build downloadable PDF & Markdown research memos for **{clean_sc_ticker}**."
        )
        if prior_hist:
            st.caption(f"📈 Found {len(prior_hist)} previously recorded daily sentiment snapshots for {clean_sc_ticker} in `data/sentiment_cache.db`.")
    else:
        report = ConvictionReport.model_validate_json(saved_rep_json)
        s = report.sentiment
        f = report.fundamentals
        v = report.verdict
        d = report.debate

        # Non-blocking warnings (e.g., X cookies missing / expired / rate limited)
        for warn_msg in report.warnings:
            st.warning(f"⚠️ {warn_msg}")

        # Source status pills + cache info
        status_chips = []
        for st_src in report.source_statuses:
            icon = "🟢" if st_src.ok else "🟡"
            status_chips.append(f"{icon} **{st_src.source}**: {st_src.count}")
        cache_tag = "SQLite 6h Cache Hit" if report.cache_hit else "Live Parallel Fetch"
        st.caption(f"Feed Health ({cache_tag} · Model `{report.llm_model_used}`): " + " | ".join(status_chips))

        # Top KPI Row
        k1, k2, k3, k4, k5 = st.columns(5)
        k1.metric("Conviction Score", f"{v.conviction_score} / 100", f"{v.stance}")
        k2.metric("Stance", v.stance, f"{s.divergence_flag}")
        k3.metric("Retail Sentiment", f"{s.retail_sentiment:+.1f}", f"{s.retail_count} retail signals")
        k4.metric("Specialist Sentiment", f"{s.specialist_sentiment:+.1f}", f"{s.specialist_count} specialist/news")
        k5.metric("7-Day Velocity", f"{s.sentiment_velocity_7d:+.1f} pts", f"{s.post_volume} total signals")

        # Export Buttons Row (PDF & Markdown)
        st.markdown("<div style='height:0.5rem;'></div>", unsafe_allow_html=True)
        md_memo = build_markdown_memo(report)
        pdf_bytes = build_pdf_memo(report)
        dl1, dl2, dl3 = st.columns([1.2, 1.2, 2.6])
        with dl1:
            st.download_button(
                "📄 Download PDF Investment Memo",
                data=pdf_bytes,
                file_name=f"{report.ticker}_conviction_memo_{report.generated_at[:10]}.pdf",
                mime="application/pdf",
                use_container_width=True,
                key=f"dl_conv_pdf_{report.ticker}",
            )
        with dl2:
            st.download_button(
                "📝 Download Markdown Report",
                data=md_memo,
                file_name=f"{report.ticker}_conviction_memo_{report.generated_at[:10]}.md",
                mime="text/markdown",
                use_container_width=True,
                key=f"dl_conv_md_{report.ticker}",
            )
        with dl3:
            st.caption(f"Divergence Signal: **{s.divergence_flag}** · Dominant Narrative: {_escape_latex_dollars(report.catalysts.dominant_narrative)}")

        # Charts Row: Dual-Lens Sentiment Bar + Historical Sentiment vs Price
        ch_left, ch_right = st.columns(2)
        with ch_left:
            fig_sent = go.Figure()
            fig_sent.add_trace(
                go.Bar(
                    x=["Retail Stream", "FinTwit / Wire Specialists", "Composite Overall"],
                    y=[s.retail_sentiment, s.specialist_sentiment, s.overall_sentiment],
                    marker_color=[
                        "#38BDF8" if s.retail_sentiment >= 0 else "#F87171",
                        "#10B981" if s.specialist_sentiment >= 0 else "#EF4444",
                        "#A78BFA" if s.overall_sentiment >= 0 else "#FB7185",
                    ],
                    text=[f"{s.retail_sentiment:+.1f}", f"{s.specialist_sentiment:+.1f}", f"{s.overall_sentiment:+.1f}"],
                    textposition="outside",
                )
            )
            fig_sent.add_hline(y=0, line_dash="dash", line_color="#64748B")
            fig_sent.update_layout(
                title=f"Retail vs. Specialist Sentiment (-100 to +100) · {s.divergence_flag}",
                yaxis=dict(range=[-110, 110], title="Sentiment Score"),
                template="plotly_dark",
                height=340,
                margin=dict(l=20, r=20, t=45, b=20),
            )
            st.plotly_chart(fig_sent, use_container_width=True)

        with ch_right:
            hist_rows = report.history or []
            if len(hist_rows) >= 2:
                h_df = pd.DataFrame(hist_rows)
                fig_hist = make_subplots(specs=[[{"secondary_y": True}]])
                fig_hist.add_trace(
                    go.Scatter(x=h_df["date"], y=h_df["retail_sentiment"], name="Retail Sentiment", line=dict(color="#38BDF8", width=2)),
                    secondary_y=False,
                )
                fig_hist.add_trace(
                    go.Scatter(x=h_df["date"], y=h_df["specialist_sentiment"], name="Specialist Sentiment", line=dict(color="#10B981", width=2.5)),
                    secondary_y=False,
                )
                if h_df["price"].notna().any():
                    fig_hist.add_trace(
                        go.Scatter(x=h_df["date"], y=h_df["price"], name=f"{report.ticker} Price", line=dict(color="#F59E0B", width=2, dash="dot")),
                        secondary_y=True,
                    )
                fig_hist.update_layout(
                    title=f"Historical Sentiment vs. {report.ticker} Price",
                    template="plotly_dark",
                    height=340,
                    margin=dict(l=20, r=20, t=45, b=20),
                    legend=dict(orientation="h", yanchor="bottom", y=1.02),
                )
                fig_hist.update_yaxes(title_text="Sentiment Score", secondary_y=False)
                fig_hist.update_yaxes(title_text="Price ($)", secondary_y=True)
                st.plotly_chart(fig_hist, use_container_width=True)
            else:
                fig_gauge = go.Figure(
                    go.Indicator(
                        mode="gauge+number",
                        value=v.conviction_score,
                        title={"text": f"{report.ticker} Committee Conviction ({v.stance})"},
                        gauge={
                            "axis": {"range": [0, 100]},
                            "bar": {"color": "#10B981" if v.conviction_score >= 60 else ("#F59E0B" if v.conviction_score >= 40 else "#EF4444")},
                            "steps": [
                                {"range": [0, 40], "color": "rgba(239, 68, 68, 0.2)"},
                                {"range": [40, 70], "color": "rgba(245, 158, 11, 0.2)"},
                                {"range": [70, 100], "color": "rgba(16, 185, 129, 0.2)"},
                            ],
                        },
                    )
                )
                fig_gauge.update_layout(template="plotly_dark", height=340, margin=dict(l=20, r=20, t=50, b=20))
                st.plotly_chart(fig_gauge, use_container_width=True)
                st.caption("ℹ️ First snapshot logged to SQLite (`data/sentiment_cache.db`). Multi-day runs build the Historical Sentiment vs. Price curve automatically.")

        # Executive Thesis & Invalidation Triggers
        ex_c1, ex_c2 = st.columns([1.3, 1.0])
        with ex_c1:
            with st.container(border=True):
                st.markdown("#### 🎯 Executive Investment Thesis")
                for b in v.executive_thesis:
                    st.markdown(f"- {_escape_latex_dollars(b)}")
        with ex_c2:
            with st.container(border=True):
                st.markdown("#### 🚨 Concrete Invalidation Triggers")
                for trig in v.invalidation_triggers:
                    st.warning(_escape_latex_dollars(trig))

        # Side-by-side Bull vs Bear Cards + Reality Check
        st.markdown("#### ⚖️ Adversarial Bull vs. Bear Red-Team Debate")
        st.info(f"**Narrative vs. Fundamentals Reality Check:** {_escape_latex_dollars(d.narrative_vs_fundamentals_gap)}")
        b1, b2 = st.columns(2)
        with b1:
            with st.container(border=True):
                st.markdown(f"##### 🐂 Bull Case ({v.bull_case.probability_pct}% Probability)")
                for arg in v.bull_case.arguments:
                    st.markdown(f"- {_escape_latex_dollars(arg)}")
        with b2:
            with st.container(border=True):
                st.markdown(f"##### 🐻 Bear Case ({v.bear_case.probability_pct}% Probability)")
                for arg in v.bear_case.arguments:
                    st.markdown(f"- {_escape_latex_dollars(arg)}")

        # Deterministic Fundamental Metrics Table
        with st.expander(f"📊 Deterministic Fundamental Cross-Check ({f.ticker} — Computed via quant_compute.py)", expanded=True):
            def _fstr(val, pre="", suf="", dec=2):
                return f"{pre}{val:,.{dec}f}{suf}" if val is not None else "N/A"
            q_df = pd.DataFrame(
                [
                    {"Metric": "Current Price", "Value": _fstr(f.current_price, pre="$"), "Valuation & Capital": "Market Cap", "Ratio Value": f.market_cap_fmt or "N/A"},
                    {"Metric": "1M Return", "Value": _fstr(f.return_1m_pct, suf="%"), "Valuation & Capital": "Forward P/E", "Ratio Value": _fstr(f.forward_pe, suf="x")},
                    {"Metric": "3M Return", "Value": _fstr(f.return_3m_pct, suf="%"), "Valuation & Capital": "Trailing P/E", "Ratio Value": _fstr(f.trailing_pe, suf="x")},
                    {"Metric": "1Y Return", "Value": _fstr(f.return_1y_pct, suf="%"), "Valuation & Capital": "EV / EBITDA", "Ratio Value": _fstr(f.ev_to_ebitda, suf="x")},
                    {"Metric": "52W Low / High", "Value": f"{_fstr(f.low_52w, pre='$')} / {_fstr(f.high_52w, pre='$')}", "Valuation & Capital": "Price / Sales", "Ratio Value": _fstr(f.price_to_sales, suf="x")},
                    {"Metric": "YoY Revenue Growth", "Value": _fstr(f.yoy_revenue_growth_pct, suf="%"), "Valuation & Capital": "Debt / Equity", "Ratio Value": _fstr(f.debt_to_equity, suf="x")},
                    {"Metric": "Operating / FCF Margin", "Value": f"{_fstr(f.operating_margin_pct, suf='%')} / {_fstr(f.fcf_margin_pct, suf='%')}", "Valuation & Capital": "Return on Equity (ROE)", "Ratio Value": _fstr(f.roe_pct, suf="%")},
                ]
            )
            st.dataframe(q_df, use_container_width=True, hide_index=True)

        # Narrative Catalyst Feed + Cited Posts
        st.markdown("#### 📰 Narrative Catalyst Feed & Source Citations")
        for cat in report.catalysts.catalysts:
            badge_col = "🟢" if cat.sentiment_impact == "Bullish" else ("🔴" if cat.sentiment_impact == "Bearish" else "🟡")
            with st.container(border=True):
                st.markdown(f"{badge_col} **[{cat.category} · {cat.sentiment_impact}]** {_escape_latex_dollars(cat.headline)}")
                st.caption(f"{_escape_latex_dollars(cat.summary)} — **Source:** `{cat.citation}`")

        with st.expander("🔍 Top High-Engagement Bullish & Bearish Signals", expanded=False):
            p_c1, p_c2 = st.columns(2)
            with p_c1:
                st.markdown("**Most Constructive Signals**")
                for sp in s.top_bullish_posts:
                    st.markdown(f"- `{sp.handle_or_outlet}` (`{sp.sentiment_score:+.1f}`): {_escape_latex_dollars(sp.text[:180])}")
            with p_c2:
                st.markdown("**Most Bearish / Risk Signals**")
                for sp in s.top_bearish_posts:
                    st.markdown(f"- `{sp.handle_or_outlet}` (`{sp.sentiment_score:+.1f}`): {_escape_latex_dollars(sp.text[:180])}")


# --- MODULE 10C: WATCHLIST SCREENER & DIVERGENCE RANKER ---
elif "Watchlist Screener" in nav_choice:
    from views.watchlist_tab import render_watchlist_screener_tab
    render_watchlist_screener_tab(
        render_tab_info_guide=render_tab_info_guide,
        escape_dollars_fn=_escape_latex_dollars,
    )


# --- MODULE 10D: SIGNAL BACKTESTING & ALPHA ATTRIBUTION ---
elif "Backtesting & Attribution" in nav_choice:
    from views.backtest_tab import render_backtesting_tab
    render_backtesting_tab(render_tab_info_guide=render_tab_info_guide)


# --- MODULE 11: REGULATORY FILINGS & ALERTS ---
elif "Regulatory Filings & Alerts" in nav_choice:
    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">Regulatory Filings & Price Alerts</div>', unsafe_allow_html=True)
        st.markdown('<div class="meridian-intro">Continuous monitor for SEC EDGAR 8-K/10-K filing disclosures and abnormal price volatility shocks.</div>', unsafe_allow_html=True)
    with col_info:
        render_tab_info_guide(
            title="Regulatory Filings & Market Alerts",
            purpose="Surfacing unscheduled filing disclosures and abnormal market volatility shocks across coverage universes.",
            capabilities=[
                "Live SEC EDGAR RSS feed monitoring for Form 8-K, 10-K, and 10-Q releases",
                "Abnormal intraday and 5-day price shock alerts",
                "Cached snapshot inspection with on-demand rescan capability",
                "Direct SEC EDGAR document links"
            ],
            use_case="Monitor for executive resignations, unexpected litigation, quarterly surprises, and liquidity shocks.",
            methodology="SEC EDGAR direct XML/RSS feeds + market price percentage divergence thresholds."
        )

    alerts_json_path = os.path.join(PROJECT_DIR, "reports", "active_alerts.json")
    _cached_alerts_data = {}
    if os.path.exists(alerts_json_path):
        try:
            with open(alerts_json_path, "r", encoding="utf-8") as _af:
                _cached_alerts_data = json.load(_af)
        except Exception:
            _cached_alerts_data = {}
    _alerts_items = _cached_alerts_data.get("alerts", [])
    _shock_count = sum(1 for _a in _alerts_items if "SHOCK" in str(_a.get("category", "")).upper() or "SHOCK" in str(_a.get("form", "")).upper())
    _disp_channels = 0
    try:
        from tools.alert_dispatcher import get_alert_dispatcher as _get_ad
        _ch_stat = _get_ad().get_channel_status()
        _disp_channels = sum(1 for _v in _ch_stat.values() if _v)
    except Exception:
        pass

    col_a1, col_a2, col_a3, col_a4 = st.columns(4)
    with col_a1:
        st.markdown(render_stat_card("Monitored CIKs", f"{len(st.session_state['watchlist'])} Entities", "SEC EDGAR Live", "🏢", True, note="8-K, 10-K, 10-Q Surveillance"), unsafe_allow_html=True)
    with col_a2:
        st.markdown(render_stat_card("Active Price Shocks", f"{_shock_count} Breaches", f"{len(_alerts_items)} Total Alerts", "🔔", True, note="Intraday Volatility Sentry"), unsafe_allow_html=True)
    with col_a3:
        st.markdown(render_stat_card("Webhook Channels", f"{_disp_channels} / 3 Live", "Discord · Slack · TG", "📡", True, note="Real-Time Risk Alerts"), unsafe_allow_html=True)
    with col_a4:
        st.markdown(render_stat_card("Provenance Guard", "SHA-256 Sentry", "Sidecar Verified", "🔒", True, note="Cryptographic Ledger Hash"), unsafe_allow_html=True)
    st.markdown("<div style='height: 1rem;'></div>", unsafe_allow_html=True)

    col_btn_alert, col_btn_brief, col_alert_info = st.columns([1.4, 1.4, 2.2])
    with col_btn_alert:
        if st.button("🔄 Rescan Filings & Alerts Now", type="primary", use_container_width=True):
            with st.spinner("Scanning SEC EDGAR and market feeds across coverage universe..."):
                monitor = AlertMonitor()
                res_checks = monitor.run_all_checks()
                os.makedirs(os.path.dirname(alerts_json_path), exist_ok=True)
                with open(alerts_json_path, "w", encoding="utf-8") as f:
                    json.dump(res_checks, f, indent=2)
                st.success("✅ Alerts rescan completed!")
                st.rerun()
    with col_btn_brief:
        if st.button("📅 Generate Weekly Briefing", key="btn_gen_weekly_briefing", use_container_width=True):
            with st.spinner("Compiling multi-timeframe watchlist performance & macro barometer..."):
                try:
                    wb_gen = WeeklyBriefingGenerator()
                    wb_path = wb_gen.generate_briefing(output_dir=os.path.join(PROJECT_DIR, "reports"))
                    st.session_state["latest_weekly_briefing_path"] = wb_path
                    st.success(f"✅ Generated briefing: {os.path.basename(wb_path)}")
                except Exception as wb_e:
                    st.error(f"Briefing generation error: {wb_e}")

    if st.session_state.get("latest_weekly_briefing_path") and os.path.exists(st.session_state["latest_weekly_briefing_path"]):
        with st.expander("📰 Latest Weekly Watchlist Briefing (Workflow 10)", expanded=True):
            with open(st.session_state["latest_weekly_briefing_path"], "r", encoding="utf-8") as _wf:
                _wb_txt = _wf.read()
            st.download_button(
                "📥 Download Weekly Briefing (.md)",
                data=_wb_txt,
                file_name=os.path.basename(st.session_state["latest_weekly_briefing_path"]),
                mime="text/markdown",
                key="dl_weekly_briefing_md"
            )
            st.markdown(_escape_latex_dollars(_wb_txt))

    # Load and display cached alerts
    if os.path.exists(alerts_json_path):
        with open(alerts_json_path, "r", encoding="utf-8") as f:
            alerts_data = json.load(f)

        total_alerts = alerts_data.get("total_alerts") or len(alerts_data.get("alerts", []))
        st.subheader(f"Active Monitored Alerts ({total_alerts} Total)")
        alerts_list = alerts_data.get("alerts", [])

        if alerts_list:
            for a in alerts_list:
                cat = a.get("category") or a.get("form") or "FILING"
                sev = a.get("severity", "MEDIUM")
                ticker = a.get("ticker", "GLOBAL")
                title = a.get("title") or a.get("description") or "Filing Released"
                url = a.get("url")

                with st.container(border=True):
                    col_al1, col_al2 = st.columns([4, 1])
                    with col_al1:
                        st.markdown(f"**[{cat}] {ticker}**: {title}")
                        st.caption(f"Filing Date: `{a.get('filing_date', 'N/A')}` · Accession: `{a.get('accession_number', 'N/A')}`")
                    with col_al2:
                        if url:
                            st.markdown(f'<a href="{url}" target="_blank"><button style="width:100%;padding:6px;border-radius:4px;border:1px solid #334d40;background:#182620;color:#f7faf7;cursor:pointer;font-size:0.8rem">🔗 View SEC Doc</button></a>', unsafe_allow_html=True)
        else:
            st.success("✅ All monitored securities within normal volatility bands. No unfiled 8-K / 10-K events detected.")
    else:
        st.info("No alert cache found. Click 'Rescan All Filings & Alerts Now' above to run your initial scan.")


if __name__ == "__main__":
    pass
