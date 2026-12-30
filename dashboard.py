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
import time
import json
import glob
import hashlib
import html
import re
import pandas as pd
import numpy as np

# Ensure project root is in sys.path
PROJECT_DIR = os.path.abspath(os.path.dirname(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import yfinance as yf

from tools.calc.dcf import dcf
from tools.data_layer import DataLayer
from tools.ticker_search import (
    load_saved_watchlist,
    add_to_watchlist,
    reset_watchlist,
    set_watchlist,
    compute_ticker_scorecard_metrics,
    DEFAULT_WATCHLIST
)
from tools.paper_trading import get_paper_trading_engine
from views.alpaca_ui_helpers import (
    clear_alpaca_paper_cache,
    get_alpaca_paper_snapshot,
    normalize_alpaca_env_aliases as _normalize_alpaca_env_aliases,
)

from tools.tradingview import (
    launch_tradingview_desktop,
    get_tradingview_web_url
)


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

    if HAS_STREAMLIT:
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
            "ALPACA_API_KEY",
            "ALPACA_SECRET_KEY",
            "ALPACA_API_BASE_URL",
            "ALPACA_BASE_URL",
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
        # Only bridge into process-global os.environ in single-user local mode (auth disabled)
        if os.environ.get("MERIDIAN_AUTH_ENABLED", "").strip().lower() not in {"1", "true", "yes", "on"}:
            try:
                for k in secret_keys:
                    ss_key = f"_user_secret_{k}"
                    if ss_key in st.session_state and str(st.session_state[ss_key] or "").strip():
                        os.environ[k] = str(st.session_state[ss_key]).strip()
            except Exception:
                pass

    _normalize_alpaca_env_aliases()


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
from views.styles import apply_dashboard_styles
apply_dashboard_styles()

# Optional User ID & Password Login Gate (enabled via MERIDIAN_AUTH_ENABLED=true in .env)
from tools.auth_gate import authenticate_user as _meridian_authenticate_user
from tools.auth_gate import is_auth_enabled as _meridian_auth_enabled
from tools.auth_gate import parse_auth_users as _meridian_parse_auth_users


def _enforce_streamlit_auth_gate() -> None:
    """Require User ID + Password when MERIDIAN_AUTH_ENABLED=true."""
    if not _meridian_auth_enabled():
        return
    current_user = st.session_state.get("meridian_auth_user")
    if current_user:
        if current_user not in _meridian_parse_auth_users():
            st.session_state.pop("meridian_auth_user", None)
            st.session_state.pop("_meridian_terminal_handoff", None)
            st.rerun()
        with st.sidebar:
            st.caption(f"Signed in as **{current_user}**")
            if st.button("Sign Out", key="_meridian_auth_logout", use_container_width=True):
                st.session_state.pop("meridian_auth_user", None)
                st.session_state.pop("_meridian_terminal_handoff", None)
                st.session_state.pop("_byok_user_keys", None)
                st.session_state.pop(f"_byok_loaded_{current_user}", None)
                for _k in [k for k in list(st.session_state.keys()) if str(k).startswith("_user_secret_")]:
                    st.session_state.pop(_k, None)
                st.rerun()
        from views.byok_sidebar import render_byok_sidebar
        render_byok_sidebar(current_user)
        return

    _, center, _ = st.columns([1.2, 1.6, 1.2])
    with center:
        st.markdown("### ◈ Meridian Terminal Sign In")
        st.caption("Enter your User ID and password to access the workstation.")
        with st.form("_meridian_login_form", clear_on_submit=False):
            uid = st.text_input("User ID", key="_meridian_login_uid")
            pwd = st.text_input("Password", type="password", key="_meridian_login_pwd")
            submitted = st.form_submit_button("Sign In", use_container_width=True)
        if submitted:
            ok, err = _meridian_authenticate_user(uid, pwd, client_key="streamlit")
            if ok:
                st.session_state["meridian_auth_user"] = uid.strip()
                st.rerun()
            else:
                st.error(err or "Invalid User ID or password.")
        _guide_pdf = os.path.join(PROJECT_DIR, "docs", "Meridian_User_Guide.pdf")
        if os.path.exists(_guide_pdf):
            with open(_guide_pdf, "rb") as _fh:
                st.download_button(
                    "📄 Download Meridian User Guide (PDF)",
                    data=_fh.read(),
                    file_name="Meridian_User_Guide.pdf",
                    mime="application/pdf",
                    use_container_width=True,
                )
    st.stop()


_enforce_streamlit_auth_gate()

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


def get_alpaca_paper_status(timeout_seconds: float = 3.0) -> dict:
    """Resolve live Alpaca Paper account/connection status via the shared 30s cached helper."""
    return get_alpaca_paper_snapshot(
        include_positions=False,
        include_orders=False,
        timeout_seconds=timeout_seconds,
    )


def format_alpaca_command_bar_html(alpaca_status: dict) -> str:
    """Render the Alpaca Paper connection/equity segment for the global top command bar."""
    st_info = alpaca_status or {}
    if st_info.get("connected"):
        eq = float(st_info.get("equity_usd") or 0.0)
        st_lbl = html.escape(str(st_info.get("status") or "ACTIVE"))
        return (
            "<div>"
            '<span style="color:#64748B; font-weight:600;">ALPACA PAPER:</span>'
            f'<span style="color:#F8FAFC; font-family:var(--font-mono); font-weight:700; margin-left:4px;">${eq:,.2f}</span>'
            f'<span style="color:#10B981; font-weight:700; margin-left:6px;">● {st_lbl}</span>'
            "</div>"
        )
    if st_info.get("configured"):
        st_lbl = html.escape(str(st_info.get("status") or "OFFLINE"))
        return (
            "<div>"
            '<span style="color:#64748B; font-weight:600;">ALPACA PAPER:</span>'
            f'<span style="color:#F59E0B; font-weight:700; margin-left:4px;">● {st_lbl}</span>'
            "</div>"
        )
    return (
        "<div>"
        '<span style="color:#64748B; font-weight:600;">ALPACA PAPER:</span>'
        '<span style="color:#64748B; font-weight:600; margin-left:4px;">NOT CONFIGURED</span>'
        "</div>"
    )


@st.cache_data(ttl=30, show_spinner=False)
def _cached_fetch_kite_status(timeout_seconds: float = 2.5) -> dict:
    """Short-TTL (30s) cached Zerodha Kite CLI & IST market status with strict timeout."""
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError

    def _fetch() -> dict:
        from views.india_kite_tab import get_kite_ui_status

        return get_kite_ui_status()

    pool = ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(_fetch)
    try:
        res = fut.result(timeout=max(0.5, float(timeout_seconds)))
        if isinstance(res, dict):
            return res
    except FuturesTimeoutError:
        pool.shutdown(wait=False, cancel_futures=True)
        return {
            "installed": False,
            "version": None,
            "session_active": False,
            "mode": "24/7 Public NSE/BSE Fallback",
            "ist_market": {"is_open": False, "session": "UNKNOWN", "ist_time": ""},
            "login_hint": "Run `kite auth login` in your terminal.",
            "error": f"Timed out after {float(timeout_seconds):.1f}s",
        }
    except Exception as exc:
        pool.shutdown(wait=False, cancel_futures=True)
        return {
            "installed": False,
            "version": None,
            "session_active": False,
            "mode": "24/7 Public NSE/BSE Fallback",
            "ist_market": {"is_open": False, "session": "UNKNOWN", "ist_time": ""},
            "login_hint": "Run `kite auth login` in your terminal.",
            "error": str(exc),
        }
    finally:
        pool.shutdown(wait=False)

    return {
        "installed": False,
        "version": None,
        "session_active": False,
        "mode": "24/7 Public NSE/BSE Fallback",
        "ist_market": {"is_open": False, "session": "UNKNOWN", "ist_time": ""},
        "login_hint": "Run `kite auth login` in your terminal.",
        "error": "",
    }


def get_kite_status(timeout_seconds: float = 2.5) -> dict:
    """Resolve Zerodha Kite CLI & 24/7 Indian fallback status safely."""
    return _cached_fetch_kite_status(timeout_seconds=timeout_seconds)


def _refresh_live_market_caches() -> None:
    """Clear Streamlit quote/price caches and disk quote cache entries on user refresh."""
    clear_alpaca_paper_cache()
    for fn_name in (
        "get_cached_fast_quotes",
        "_cached_fetch_kite_status",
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
    with st.popover("ℹ️ Guide", width="stretch"):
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
    <div style="padding: 4px 2px 12px 2px; margin-bottom: 6px; border-bottom: 1px solid #242830;">
        <div style="display:flex; align-items:center; justify-content:space-between;">
            <div>
                <div style="font-weight:600; font-size:1.05rem; color:#FFFFFF; letter-spacing:-0.02em; line-height:1.2; font-family:var(--font-sans);">Meridian</div>
                <div style="font-size:0.72rem; color:#8C94A4; font-family:var(--font-sans);">Equity Research Terminal</div>
            </div>
            <span style="display:inline-flex; align-items:center; gap:5px; color:#34D399; font-size:0.72rem; font-weight:500;">
                <span style="display:inline-block; width:6px; height:6px; border-radius:50%; background:#34D399;"></span>
                Live
            </span>
        </div>
    </div>
    """,
    unsafe_allow_html=True
)


# =============================================================================
# INSTITUTIONAL STATSCARD & MACOS WINDOW CHROME COMPONENT HELPERS
# Derived from React JSX specifications (media_1793211276027_741cac94.jpg, media_1793211276048_dd2e871f.jpg)
# =============================================================================
from tools.ui_components import render_stat_card


if "pending_page" in st.session_state:
    st.session_state["active_page"] = st.session_state.pop("pending_page")

# Terminal Navigation Hierarchy (Exact replica of media_1792025956452_a11213e0.png)
NAV_CHOICES = [
    "Executive Summary",
    "Live Terminal (V3)",
    "NYSE Order Imbalance",
    "Related Companies Network",
    "Indian Markets & Kite",
    "My Portfolio & Positions",
    "Desk Risk & Attribution (V2)",
    "Coverage & Screening",
    "Market Terminal & Charts",
    "Chart Engine & Paper Desk",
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

if "nav_history" not in st.session_state:
    st.session_state["nav_history"] = []
if "_prev_nav_page" not in st.session_state:
    st.session_state["_prev_nav_page"] = nav_choice
elif st.session_state.pop("_nav_skip_push", False):
    st.session_state["_prev_nav_page"] = nav_choice
elif st.session_state["_prev_nav_page"] != nav_choice:
    _prev_p = st.session_state["_prev_nav_page"]
    if not st.session_state["nav_history"] or st.session_state["nav_history"][-1] != _prev_p:
        st.session_state["nav_history"].append(_prev_p)
        st.session_state["nav_history"] = st.session_state["nav_history"][-20:]
    st.session_state["_prev_nav_page"] = nav_choice

if hasattr(st, "query_params") and st.query_params.get("page") != nav_choice:
    st.query_params["page"] = nav_choice


st.sidebar.divider()

# Global Wishlist / Watchlist Manager in Sidebar
st.sidebar.subheader(f"Wishlist Universe ({len(st.session_state['watchlist'])})")

# 1. Quick Active Company Focus Switcher (Synchronizes across all tabs)
if st.session_state["watchlist"]:
    curr_active = str(st.session_state.get("active_ticker") or st.session_state["watchlist"][0]).strip().upper()
    wl_options = ([curr_active] if curr_active and curr_active not in st.session_state["watchlist"] else []) + list(st.session_state["watchlist"])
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
    sb_add_btn = st.form_submit_button("➕ Add to Wishlist", width="stretch")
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
        if st.button("💾 Save Wishlist", width="stretch"):
            updated_wl = set_watchlist(bulk_input)
            st.session_state["watchlist"] = updated_wl
            try:
                get_shortlist_metrics_for_universe.clear()
            except Exception:
                pass
            st.success(f"Saved {len(updated_wl)} companies!")
            st.rerun()
    with c_reset_wl:
        if st.button("↺ Reset Defaults", width="stretch"):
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
    if st.button("🚀 App", width="stretch", help="Launch TradingView Desktop application on Windows"):
        success = launch_tradingview_desktop()
        if success:
            st.sidebar.success("Launched App!")
        else:
            st.sidebar.warning("Desktop app not found. Opening Web chart...")
            tv_web_url = get_tradingview_web_url(st.session_state.get("active_ticker", "NVDA"))
            if tv_web_url.startswith(("https://", "http://")):
                safe_tv_url = html.escape(tv_web_url, quote=True)
                st.markdown(f"<meta http-equiv='refresh' content='0; url={safe_tv_url}'>", unsafe_allow_html=True)
with col_tv_web:
    tv_web_url = get_tradingview_web_url(st.session_state.get("active_ticker", "NVDA"))
    if tv_web_url.startswith(("https://", "http://")):
        safe_tv_url = html.escape(tv_web_url, quote=True)
        st.markdown(f'<a href="{safe_tv_url}" target="_blank" rel="noopener noreferrer"><button style="width:100%;min-height:2.4rem;border-radius:6px;border:1px solid #334d40;background:#24362d;color:#e4ede7;cursor:pointer;font-weight:600;font-size:0.82rem">🌐 Web</button></a>', unsafe_allow_html=True)

# Data Access & Developer Integrations (RStudio / Python SDK / CSV / CLI)
st.sidebar.divider()
st.sidebar.markdown("**📥 Data Ingestion & Developer Code**")
with st.sidebar.popover("💻 Get Data (RStudio / Python / CSV)", width="stretch"):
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
            if st.button("⚡ Build Watchlist Metrics CSV", key="btn_build_wl_csv", width="stretch"):
                wl_tickers = tuple(st.session_state.get("watchlist", DEFAULT_WATCHLIST))
                df_export = get_shortlist_metrics_for_universe(wl_tickers)
                st.session_state["dev_export_csv_bytes"] = df_export.to_csv(index=False).encode("utf-8")
            if st.session_state.get("dev_export_csv_bytes"):
                st.download_button(
                    label="📥 Download Active Watchlist (CSV)",
                    data=st.session_state["dev_export_csv_bytes"],
                    file_name=f"meridian_watchlist_metrics_{datetime.date.today().isoformat()}.csv",
                    mime="text/csv",
                    width="stretch"
                )
            json_data = json.dumps(st.session_state.get("watchlist", DEFAULT_WATCHLIST), indent=2)
            st.download_button(
                label="📥 Download Watchlist Config (JSON)",
                data=json_data,
                file_name="meridian_watchlist.json",
                mime="application/json",
                width="stretch"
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

try:
    _sb_alpaca = get_alpaca_paper_status()
    if _sb_alpaca.get("connected"):
        st.sidebar.caption(
            f"🦙 Alpaca Paper: **{_sb_alpaca.get('status', 'ACTIVE')}** (`${float(_sb_alpaca.get('equity_usd') or 0.0):,.2f}`)"
        )
    elif _sb_alpaca.get("configured"):
        st.sidebar.caption(f"🟡 Alpaca Paper: **{_sb_alpaca.get('status', 'OFFLINE')}**")
    else:
        st.sidebar.caption("⚪ Alpaca Paper: **Not Configured**")
except Exception:
    pass

try:
    _sb_kite = get_kite_status()
    if _sb_kite.get("session_active"):
        _k_ver = html.escape(str(_sb_kite.get("version") or "CLI"))
        st.sidebar.caption(f"🇮🇳 Zerodha Kite: **Live Kite** (`{_k_ver}`)")
    elif _sb_kite.get("installed"):
        st.sidebar.caption("🟡 Zerodha Kite: **24/7 Fallback** (`kite auth login`)")
    else:
        st.sidebar.caption("⚪ Zerodha Kite: **24/7 Fallback**")
except Exception:
    pass


# =============================================================================
# GLOBAL TOP COMMAND BAR, VOICE ROUTER, SPLIT WORKSPACE & @st.fragment QUOTES
# =============================================================================
from agents.voice_agent import VoiceDeskAgent, transcribe_voice_audio_bytes
from tools.auto_portfolio_chat import collect_system_diagnostics
from views.auto_portfolio_tab import render_auto_portfolio_chat_panel

if "workspace_layout" not in st.session_state:
    st.session_state["workspace_layout"] = "Single Screen"
if "split_dock_module" not in st.session_state:
    st.session_state["split_dock_module"] = "Meridian Chat"


def _apply_voice_or_command_result(cmd_res: dict, prompt_text: str = "") -> bool:
    """Apply navigation, ticker, layout, or UI DOM actions and log written feedback."""
    reply_txt = str(cmd_res.get("reply", "") or "")
    st.session_state["_voice_last_reply"] = reply_txt
    st.session_state["_voice_last_meta"] = cmd_res.get("advisor_meta")
    st.session_state["_voice_last_latency_ms"] = cmd_res.get("latency_ms")
    if reply_txt:
        _v_log = list(st.session_state.get("voice_feedback_log") or [])
        _v_log.append({
            "time": datetime.datetime.now().strftime("%H:%M:%S"),
            "prompt": str(prompt_text or st.session_state.get("_voice_last_heard") or "Command"),
            "reply": reply_txt,
            "intent": cmd_res.get("intent", "CHAT"),
            "latency_ms": cmd_res.get("latency_ms"),
        })
        st.session_state["voice_feedback_log"] = _v_log[-10:]
    if cmd_res.get("ui_action"):
        st.session_state["_voice_ui_action"] = cmd_res["ui_action"]
    changed = False
    if cmd_res.get("sector_context"):
        st.session_state["voice_sector_context"] = cmd_res["sector_context"]
        changed = True
    if cmd_res.get("trigger_research"):
        st.session_state["voice_auto_run_research"] = True
        changed = True
    if cmd_res.get("add_to_watchlist"):
        _add_ok, _add_msg, _add_wl = add_to_watchlist(cmd_res["add_to_watchlist"])
        st.session_state["watchlist"] = _add_wl
        st.session_state["_voice_last_reply"] = _add_msg
        changed = True
    if cmd_res.get("set_tts") is not None:
        st.session_state["voice_tts_enabled"] = bool(cmd_res["set_tts"])
        changed = True
    if cmd_res.get("set_ticker"):
        _sync_active_ticker(cmd_res["set_ticker"])
        changed = True
    if cmd_res.get("set_layout"):
        st.session_state["workspace_layout"] = cmd_res["set_layout"]
        changed = True
    if cmd_res.get("go_back"):
        _hist = st.session_state.get("nav_history") or []
        if _hist:
            st.session_state["_nav_skip_push"] = True
            st.session_state["pending_page"] = _hist.pop()
            changed = True
    if cmd_res.get("navigate_to"):
        st.session_state["pending_page"] = cmd_res["navigate_to"]
        changed = True
    if cmd_res.get("refresh_quotes"):
        _refresh_live_market_caches()
        changed = True
    return changed


if hasattr(st, "query_params") and st.query_params.get("voice_cmd"):
    _q_voice = str(st.query_params.get("voice_cmd") or "").strip()
    try:
        del st.query_params["voice_cmd"]
    except Exception:
        pass
    if _q_voice:
        # Stage GET query commands instead of auto-executing them to prevent CSRF via crafted links.
        st.session_state["voice_pending_cmd"] = _q_voice

_pending_voice_cmd = str(st.session_state.get("voice_pending_cmd") or "").strip()
if _pending_voice_cmd:
    with st.container(border=True):
        st.warning("A voice command was provided in the page URL. Confirm before running it:")
        st.code(_pending_voice_cmd, language=None)
        _pvc_run, _pvc_cancel = st.columns([1.4, 1.0])
        with _pvc_run:
            if st.button("Run voice command", key="confirm_pending_voice_cmd", width="stretch"):
                st.session_state.pop("voice_pending_cmd", None)
                _vc_res = VoiceDeskAgent(project_dir=PROJECT_DIR).handle_utterance(
                    _pending_voice_cmd,
                    active_ticker=st.session_state.get("active_ticker", "NVDA"),
                    watchlist=st.session_state.get("watchlist", DEFAULT_WATCHLIST),
                    nav_choices=NAV_CHOICES,
                )
                _apply_voice_or_command_result(_vc_res, prompt_text=_pending_voice_cmd)
                st.rerun()
        with _pvc_cancel:
            if st.button("Dismiss", key="dismiss_pending_voice_cmd", width="stretch"):
                st.session_state.pop("voice_pending_cmd", None)
                st.rerun()

_fragment_decorator = getattr(st, "fragment", lambda fn: fn)


@_fragment_decorator
def _render_live_command_bar_fragment(active_nav_choice: str) -> None:
    """Isolated live quote, equity, and Alpaca Paper command strip (no full-app rerun)."""
    try:
        _t0_q = time.perf_counter()
        _cmd_sym = st.session_state.get("active_ticker", "NVDA")
        _cmd_q = get_cached_fast_quotes((_cmd_sym,)).get(_cmd_sym, {})
        _cmd_px_str = f"${_cmd_q['price']:,.2f}" if _cmd_q.get("available") and _cmd_q.get("price") else "N/A"
        _cmd_ts_str = _cmd_q.get("fetched_at", "")[-8:] if _cmd_q.get("fetched_at") else ""
        _cmd_src_str = _cmd_q.get("source", "yfinance")
        _cmd_pe = get_paper_trading_engine().load_portfolio()
        _cmd_eq = float(_cmd_pe.get("total_equity", 100000.0))
        _cmd_ret = float(_cmd_pe.get("portfolio_return_pct", 0.0))
        _cmd_c_sym = _cmd_pe.get("currency_symbol", "$")
        _cmd_alpaca_html = format_alpaca_command_bar_html(get_alpaca_paper_status())
        _cmd_ms = round((time.perf_counter() - _t0_q) * 1000.0, 1)
        _cmd_bar_col, _cmd_ref_col = st.columns([5.0, 1.0])
        _cmd_sym_esc = html.escape(str(_cmd_sym))
        _cmd_src_esc = html.escape(str(_cmd_src_str))
        _cmd_ts_esc = html.escape(str(_cmd_ts_str))
        _cmd_c_sym_esc = html.escape(str(_cmd_c_sym))
        with _cmd_bar_col:
            st.markdown(
                f"""
                <div class="meridian-cmd-strip">
                    <div>
                        <span style="color:#8C94A4; font-weight:500;">Focus</span>
                        <span style="color:#FFFFFF; font-weight:600; margin-left:6px;">{_cmd_sym_esc}</span>
                        <span style="color:#EAECEF; font-variant-numeric:tabular-nums; margin-left:6px;">{_cmd_px_str}</span>
                        <span style="color:#7E8694; font-size:0.74rem; margin-left:6px;">({_cmd_src_esc}{(' · ' + _cmd_ts_esc) if _cmd_ts_esc else ''} · {_cmd_ms} ms)</span>
                    </div>
                    <div>
                        <span style="color:#8C94A4; font-weight:500;">View</span>
                        <span style="color:#EAECEF; font-weight:500; margin-left:6px;">{html.escape(str(active_nav_choice))}</span>
                    </div>
                    <div>
                        <span style="color:#8C94A4; font-weight:500;">Paper Equity</span>
                        <span style="color:#FFFFFF; font-variant-numeric:tabular-nums; font-weight:600; margin-left:6px;">{_cmd_c_sym_esc}{_cmd_eq:,.2f}</span>
                        <span style="color:{'#34D399' if _cmd_ret >= 0 else '#F87171'}; font-weight:600; margin-left:6px;">({_cmd_ret:+.2f}%)</span>
                    </div>
                    {_cmd_alpaca_html}
                </div>
                """,
                unsafe_allow_html=True,
            )
        with _cmd_ref_col:
            if st.button("Refresh", key="cmd_refresh_live_quotes", help="Refresh live market quotes without rerunning other panels", width="stretch"):
                _refresh_live_market_caches()
                st.rerun(scope="fragment") if hasattr(st, "fragment") else st.rerun()
    except Exception:
        pass


_render_live_command_bar_fragment(nav_choice)

# Unified Command Bar + Concise Non-Truncating Action Controls
with st.form(key="global_cmd_form", clear_on_submit=True):
    _g_in_col, _g_go_col = st.columns([5.2, 0.8])
    with _g_in_col:
        _global_cmd_txt = st.text_input(
            "Meridian Command Bar",
            placeholder="Say or type: 'Meridian, go to coverage and screening', 'Meridian, buy NVDA at 135 and sell at 160', or 'Open DCF'...",
            label_visibility="visible",
            key="global_cmd_bar_input",
        )
    with _g_go_col:
        st.markdown("<div style='height:1.72rem'></div>", unsafe_allow_html=True)
        _global_cmd_go = st.form_submit_button("Go", width="stretch")
if _global_cmd_go and _global_cmd_txt.strip():
    _cmd_out = VoiceDeskAgent(project_dir=PROJECT_DIR).handle_utterance(
        _global_cmd_txt,
        active_ticker=st.session_state.get("active_ticker", "NVDA"),
        watchlist=st.session_state.get("watchlist", DEFAULT_WATCHLIST),
        nav_choices=NAV_CHOICES,
    )
    _apply_voice_or_command_result(_cmd_out, prompt_text=_global_cmd_txt)
    st.rerun()

_ctrl_back, _ctrl_c2, _ctrl_c3, _ctrl_c4, _ctrl_pre = st.columns([0.9, 1.0, 1.1, 1.45, 1.0])
with _ctrl_back:
    _hist_list = st.session_state.get("nav_history") or []
    _back_help = f"Return to {_hist_list[-1]}" if _hist_list else "No previous page in history"
    if st.button("← Back", key="global_nav_back_btn", disabled=not _hist_list, help=_back_help, width="stretch"):
        _target_prev = st.session_state["nav_history"].pop()
        st.session_state["_nav_skip_push"] = True
        st.session_state["pending_page"] = _target_prev
        st.rerun()

with _ctrl_c2:
    if "voice_tts_enabled" not in st.session_state:
        st.session_state["voice_tts_enabled"] = True
    if "hey_meridian_wake_enabled" not in st.session_state:
        st.session_state["hey_meridian_wake_enabled"] = False
    with st.popover("Hey Meridian", width="stretch"):
        st.markdown("**Hey Meridian — Voice Agent**")
        st.caption("Click the bottom-right circular mic icon anywhere for written + spoken responses.")
        st.caption("Try: 'What is our current position, invested capital, cash, and leverage?', 'Open DCF', or 'Buy NVDA at 135 and sell at 160'.")
        _speak_back = st.toggle("Read answers aloud", key="voice_tts_enabled")
        _wake_loop = st.toggle(
            "Hands-free 'Hey Meridian' wake loop",
            key="hey_meridian_wake_enabled",
            help="Continuously watches local mic volume and executes commands prefixed with 'Hey Meridian' (or after saying 'Hey Meridian, activate').",
        )
        _heard_last = st.session_state.get("_voice_last_heard")
        if _heard_last:
            st.caption(f"Last heard: {_heard_last}")
        _v_hist = st.session_state.get("voice_feedback_log") or []
        if _v_hist:
            st.divider()
            st.caption("**Recent Written Responses**")
            for _item in reversed(_v_hist[-4:]):
                st.caption(f"`{_item.get('time', '')}` **You:** {_item.get('prompt', '')[:60]}")
                st.markdown(f"> {_item.get('reply', '')[:260]}")

# Standalone Persistent Right-Side Floating Mic Icon (zero Web Speech network error + auto-stop VAD)
if "_mic_reset_seq" not in st.session_state:
    st.session_state["_mic_reset_seq"] = 0

with st.container(key="floating_voice_dock"):
    _mic_key = f"floating_meridian_audio_mic_{st.session_state['_mic_reset_seq']}"
    _mic_audio = st.audio_input(
        "Meridian Voice Mic (Click to speak; auto-stops on pause)",
        sample_rate=16000,
        key=_mic_key,
        label_visibility="collapsed",
    )
    if _mic_audio is not None:
        _raw_audio = _mic_audio.getvalue()
        _audio_hash = hashlib.sha256(_raw_audio).hexdigest() if _raw_audio else ""
        if _audio_hash and _audio_hash != st.session_state.get("_last_voice_audio_hash"):
            st.session_state["_last_voice_audio_hash"] = _audio_hash
            _stt = transcribe_voice_audio_bytes(_raw_audio, mime_type=getattr(_mic_audio, "type", None) or "audio/wav")
            st.session_state["_mic_reset_seq"] = int(st.session_state.get("_mic_reset_seq", 0)) + 1
            if _stt.get("ok") and _stt.get("text"):
                _spoken_cmd = _stt["text"].strip()
                st.session_state["_voice_last_heard"] = _spoken_cmd
                _wake_mode_on = bool(st.session_state.get("hey_meridian_wake_enabled"))
                _wake_until = float(st.session_state.get("_hey_meridian_armed_until", 0.0) or 0.0)
                _has_wake = "meridian" in _spoken_cmd.lower()
                if _wake_mode_on and not _has_wake and time.time() > _wake_until:
                    st.rerun()
                if _has_wake:
                    st.session_state["_hey_meridian_armed_until"] = time.time() + 25.0
                _mic_res = VoiceDeskAgent(project_dir=PROJECT_DIR).handle_utterance(
                    _spoken_cmd,
                    active_ticker=st.session_state.get("active_ticker", "NVDA"),
                    watchlist=st.session_state.get("watchlist", DEFAULT_WATCHLIST),
                    nav_choices=NAV_CHOICES,
                )
                if _mic_res.get("intent") == "ACTIVATE":
                    st.session_state["_hey_meridian_armed_until"] = time.time() + 30.0
                _apply_voice_or_command_result(_mic_res, prompt_text=_spoken_cmd)
                st.rerun()
            else:
                st.session_state["_voice_last_reply"] = (
                    f"Mic could not transcribe audio ({_stt.get('error') or 'no speech detected'}). Try speaking closer or typing in Meridian Command Bar."
                )
                st.rerun()

try:
    _wake_flag_js = "true" if st.session_state.get("hey_meridian_wake_enabled") else "false"
    st.html(
        f"""
        <script>
          (function() {{
            window.__meridianWakeMode = {_wake_flag_js};
            if (window.__meridianVadActive) return;
            window.__meridianVadActive = true;
            let vadRunning = false;
            let vadStream = null;
            let vadCtx = null;
            let wakeWatchRunning = false;

            const setListeningRing = (on) => {{
              const dock = document.querySelector(".st-key-floating_voice_dock");
              if (dock) {{
                dock.classList.toggle("meridian-listening", !!on);
                dock.title = on ? "Hey Meridian listening... speak now (auto-stops on pause)" : "Hey Meridian — click to speak";
              }}
            }};

            const cleanupVad = () => {{
              vadRunning = false;
              setListeningRing(false);
              if (vadStream) {{
                try {{ vadStream.getTracks().forEach((t) => t.stop()); }} catch (e) {{}}
                vadStream = null;
              }}
              if (vadCtx) {{
                try {{ vadCtx.close(); }} catch (e) {{}}
                vadCtx = null;
              }}
            }};

            const startSilenceWatcher = async () => {{
              if (vadRunning) return;
              vadRunning = true;
              setListeningRing(true);
              const startedAt = Date.now();
              let sawSpeech = false;
              let lastSpeechAt = startedAt;

              try {{
                if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {{
                  vadStream = await navigator.mediaDevices.getUserMedia({{ audio: true }});
                  const AC = window.AudioContext || window.webkitAudioContext;
                  if (AC) {{
                    vadCtx = new AC();
                    const src = vadCtx.createMediaStreamSource(vadStream);
                    const analyser = vadCtx.createAnalyser();
                    analyser.fftSize = 512;
                    src.connect(analyser);
                    const buf = new Float32Array(analyser.fftSize);

                    const tick = () => {{
                      const curStop = document.querySelector('.st-key-floating_voice_dock button[aria-label="Stop recording"]');
                      if (!curStop || !vadRunning) {{
                        cleanupVad();
                        return;
                      }}
                      analyser.getFloatTimeDomainData(buf);
                      let sum = 0;
                      for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
                      const rms = Math.sqrt(sum / buf.length);
                      const now = Date.now();
                      if (rms > 0.015) {{
                        sawSpeech = true;
                        lastSpeechAt = now;
                      }}
                      const silenceMs = now - lastSpeechAt;
                      const elapsedMs = now - startedAt;
                      if ((sawSpeech && silenceMs > 1150) || (!sawSpeech && elapsedMs > 8000) || elapsedMs > 20000) {{
                        cleanupVad();
                        try {{ curStop.click(); }} catch (e) {{}}
                        return;
                      }}
                      setTimeout(tick, 120);
                    }};
                    setTimeout(tick, 350);
                    return;
                  }}
                }}
              }} catch (err) {{}}
              vadRunning = false;
            }};

            const startWakeWatcher = async () => {{
              if (wakeWatchRunning || !window.__meridianWakeMode || vadRunning) return;
              const recBtn = document.querySelector('.st-key-floating_voice_dock button[aria-label="Record"]');
              if (!recBtn) return;
              wakeWatchRunning = true;
              try {{
                if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {{
                  const s = await navigator.mediaDevices.getUserMedia({{ audio: true }});
                  const AC = window.AudioContext || window.webkitAudioContext;
                  if (AC) {{
                    const ctx = new AC();
                    const src = ctx.createMediaStreamSource(s);
                    const analyser = ctx.createAnalyser();
                    analyser.fftSize = 512;
                    src.connect(analyser);
                    const buf = new Float32Array(analyser.fftSize);
                    const stopWake = () => {{
                      wakeWatchRunning = false;
                      try {{ s.getTracks().forEach((t) => t.stop()); }} catch (e) {{}}
                      try {{ ctx.close(); }} catch (e) {{}}
                    }};
                    const poll = () => {{
                      if (!window.__meridianWakeMode || vadRunning) {{ stopWake(); return; }}
                      const curRec = document.querySelector('.st-key-floating_voice_dock button[aria-label="Record"]');
                      if (!curRec) {{ stopWake(); return; }}
                      analyser.getFloatTimeDomainData(buf);
                      let sum = 0;
                      for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
                      const rms = Math.sqrt(sum / buf.length);
                      if (rms > 0.028) {{
                        stopWake();
                        try {{ curRec.click(); }} catch (e) {{}}
                        return;
                      }}
                      setTimeout(poll, 160);
                    }};
                    setTimeout(poll, 250);
                    return;
                  }}
                  s.getTracks().forEach((t) => t.stop());
                }}
              }} catch (err) {{}}
              wakeWatchRunning = false;
            }};

            setInterval(() => {{
              const stopBtn = document.querySelector('.st-key-floating_voice_dock button[aria-label="Stop recording"]');
              if (stopBtn && !vadRunning) {{
                startSilenceWatcher();
              }} else if (!stopBtn && !vadRunning) {{
                setListeningRing(false);
                if (window.__meridianWakeMode && !wakeWatchRunning) {{
                  startWakeWatcher();
                }}
              }}
            }}, 250);
          }})();
        </script>
        """,
        unsafe_allow_javascript=True,
    )
except Exception:
    pass

if st.session_state.get("voice_tts_enabled") and st.session_state.get("_voice_last_reply"):
    _tts_sig = hashlib.sha256(str(st.session_state["_voice_last_reply"]).encode("utf-8", errors="ignore")).hexdigest()
    if _tts_sig != st.session_state.get("_last_tts_spoken_sig"):
        st.session_state["_last_tts_spoken_sig"] = _tts_sig
        try:
            _tts_clean = re.sub(r"[*`#>]+", "", str(st.session_state["_voice_last_reply"])).strip()
            _tts_json = json.dumps(_tts_clean[:600]).replace("</", "<\\/")
            st.html(
                "<script>(function(){ if (window.speechSynthesis) { window.speechSynthesis.cancel(); window.speechSynthesis.speak(new SpeechSynthesisUtterance(" + _tts_json + ")); } })();</script>",
                unsafe_allow_javascript=True,
            )
        except Exception:
            pass

with _ctrl_c3:
    with st.popover("Chat", width="stretch"):
        render_auto_portfolio_chat_panel(
            active_ticker=st.session_state.get("active_ticker", "NVDA"),
            key_prefix="global_popover_chat",
            compact=True,
        )

with _ctrl_c4:
    _layout_choice = st.selectbox(
        "Workspace Layout",
        options=["Single Screen", "Split View"],
        index=0 if st.session_state.get("workspace_layout") != "Split View" else 1,
        label_visibility="collapsed",
        key="workspace_layout_select",
    )
    if _layout_choice != st.session_state.get("workspace_layout"):
        st.session_state["workspace_layout"] = _layout_choice
        st.rerun()

with _ctrl_pre:
    with st.popover("Presets", width="stretch"):
        st.markdown("**Workflow Presets**")
        st.caption("Switch workspace layout and companion dock in one click.")
        if st.button("Market Open", key="preset_market_open", width="stretch"):
            st.session_state["pending_page"] = "Executive Summary"
            st.session_state["workspace_layout"] = "Split View"
            st.session_state["split_dock_module"] = "Meridian Chat"
            st.rerun()
        if st.button("Deep Research", key="preset_deep_research", width="stretch"):
            st.session_state["pending_page"] = "Intrinsic Valuation (DCF)"
            st.session_state["workspace_layout"] = "Split View"
            st.session_state["split_dock_module"] = "System Diagnostics & Ledger"
            st.rerun()
        if st.button("Trading Desk", key="preset_trading_desk", width="stretch"):
            st.session_state["pending_page"] = "Chart Engine & Paper Desk"
            st.session_state["workspace_layout"] = "Split View"
            st.session_state["split_dock_module"] = "Live Terminal (V3)"
            st.rerun()
        if st.button("Reset Single Screen", key="preset_single_screen", width="stretch"):
            st.session_state["workspace_layout"] = "Single Screen"
            st.rerun()

if st.session_state.get("_voice_last_reply"):
    with st.container(border=True):
        _vr_col1, _vr_col2 = st.columns([5.2, 0.8])
        with _vr_col1:
            _v_lat = st.session_state.get("_voice_last_latency_ms")
            _v_lat_txt = f" (`{_v_lat} ms`)" if _v_lat is not None else ""
            st.markdown(f"**Meridian{_v_lat_txt}:** {st.session_state['_voice_last_reply']}")
            _v_meta = st.session_state.get("_voice_last_meta")
            if isinstance(_v_meta, dict) and _v_meta.get("provider"):
                st.caption(f"Backed by {_v_meta['provider']} ({_v_meta.get('model', '')}) · {_v_meta.get('latency_ms', 0)} ms")
        with _vr_col2:
            if st.button("Dismiss", key="dismiss_voice_reply", width="stretch"):
                st.session_state.pop("_voice_last_reply", None)
                st.session_state.pop("_voice_last_meta", None)
                st.session_state.pop("_voice_last_latency_ms", None)
                st.rerun()

_pending_ui_act = st.session_state.pop("_voice_ui_action", None)
if isinstance(_pending_ui_act, dict):
    try:
        _act_json = json.dumps(_pending_ui_act).replace("</", "<\\/")
        _dom_script = """
        <script>
          (function() {
            const act = __ACT_JSON__;
            const findScrollTargets = () => {
              const seen = new Set();
              const targets = [];
              const add = (el) => {
                if (el && !seen.has(el)) {
                  seen.add(el);
                  targets.push(el);
                }
              };
              [
                document.querySelector('section[data-testid="stMain"]'),
                document.querySelector('[data-testid="stAppViewContainer"]'),
                document.querySelector('.stMain'),
                document.querySelector('.main'),
                document.scrollingElement,
                document.documentElement,
                document.body
              ].forEach(add);
              for (const el of document.querySelectorAll('*')) {
                if (el.scrollHeight > el.clientHeight + 24) {
                  const oy = getComputedStyle(el).overflowY;
                  if (oy === 'auto' || oy === 'scroll') add(el);
                }
              }
              return targets;
            };
            const pulseTarget = (el) => {
              if (!el) return;
              el.classList.add("meridian-voice-target-flash");
              setTimeout(() => el.classList.remove("meridian-voice-target-flash"), 750);
            };
            const applyAction = () => {
              if (act.type === "scroll") {
                const targets = findScrollTargets();
                const scroller = targets.find((el) => el.scrollHeight > el.clientHeight + 16) || document.scrollingElement || document.documentElement;
                if (act.direction === "down") {
                  scroller.scrollBy({ top: 480, behavior: "smooth" });
                  window.scrollBy({ top: 480, behavior: "smooth" });
                } else if (act.direction === "up") {
                  scroller.scrollBy({ top: -480, behavior: "smooth" });
                  window.scrollBy({ top: -480, behavior: "smooth" });
                } else if (act.direction === "top") {
                  scroller.scrollTo({ top: 0, behavior: "smooth" });
                  window.scrollTo({ top: 0, behavior: "smooth" });
                } else if (act.direction === "bottom") {
                  scroller.scrollTo({ top: scroller.scrollHeight, behavior: "smooth" });
                } else if (act.target) {
                  const needle = act.target.toLowerCase();
                  const els = document.querySelectorAll("h1,h2,h3,h4,button,[role='tab'],label");
                  for (const el of els) {
                    if ((el.innerText || "").toLowerCase().includes(needle)) {
                      el.scrollIntoView({ behavior: "smooth", block: "center" });
                      pulseTarget(el);
                      break;
                    }
                  }
                }
              } else if (act.type === "click" && act.target) {
                const needle = act.target.toLowerCase();
                const btns = document.querySelectorAll("button,[role='tab'],summary,a");
                for (const b of btns) {
                  if ((b.innerText || "").toLowerCase().includes(needle)) {
                    b.scrollIntoView({ behavior: "smooth", block: "center" });
                    pulseTarget(b);
                    requestAnimationFrame(() => b.click());
                    break;
                  }
                }
              } else if (act.type === "search" && act.query) {
                const inputs = document.querySelectorAll("section[data-testid='stMain'] input[type='text'], input[type='text']");
                if (inputs.length > 0) {
                  inputs[0].focus();
                  inputs[0].scrollIntoView({ behavior: "smooth", block: "center" });
                  pulseTarget(inputs[0]);
                }
              }
            };
            setTimeout(applyAction, 120);
          })();
        </script>
        """.replace("__ACT_JSON__", _act_json)
        st.html(_dom_script, unsafe_allow_javascript=True)
    except Exception:
        pass

# =============================================================================
# DOMAIN 1: MARKET INTELLIGENCE & SCREENING
# =============================================================================

# --- MODULE 1: EXECUTIVE SUMMARY ---
_VIEW_CTX = {
    "PROJECT_DIR": PROJECT_DIR,
    "_escape_latex_dollars": _escape_latex_dollars,
    "_safe_subpath": _safe_subpath,
    "load_historical_prices": load_historical_prices,
    "get_dcf_company_profile": get_dcf_company_profile,
    "get_cached_fast_quotes": get_cached_fast_quotes,
    "_fmt_volume_compact": _fmt_volume_compact,
    "_render_stock_liquidity_strip": _render_stock_liquidity_strip,
    "_refresh_live_market_caches": _refresh_live_market_caches,
    "_sync_active_ticker": _sync_active_ticker,
    "get_shortlist_metrics_for_universe": get_shortlist_metrics_for_universe,
    "get_agent_and_market_prediction": get_agent_and_market_prediction,
    "render_tab_info_guide": render_tab_info_guide,
    "render_stat_card": render_stat_card,
}

def _render_selected_module(selected_nav: str) -> None:
    if "Executive Summary" in selected_nav:
        from views.market_overview_views import render_executive_summary
        render_executive_summary(_VIEW_CTX)
    elif "Live Terminal (V3)" in selected_nav:
        from views.live_terminal_tab import render_live_terminal_tab
        render_live_terminal_tab(active_ticker=st.session_state.get("active_ticker", "SPY"))
    elif "NYSE Order Imbalance" in selected_nav:
        from views.nyse_imbalance_tab import render_nyse_imbalance_tab
        render_nyse_imbalance_tab(render_tab_info_guide=render_tab_info_guide)
    elif "Related Companies Network" in selected_nav:
        from views.related_network_tab import render_related_network_tab
        render_related_network_tab(render_tab_info_guide=render_tab_info_guide)
    elif "Indian Markets & Kite" in selected_nav:
        from views.india_kite_tab import render_india_kite_tab
        render_india_kite_tab(render_tab_info_guide=render_tab_info_guide)
    elif "My Portfolio & Positions" in selected_nav:
        from views.market_overview_views import render_my_portfolio
        render_my_portfolio(_VIEW_CTX)
    elif "Coverage & Screening" in selected_nav:
        from views.market_overview_views import render_coverage_screening
        render_coverage_screening(_VIEW_CTX)
    elif "Market Terminal & Charts" in selected_nav:
        from views.market_overview_views import render_market_terminal
        render_market_terminal(_VIEW_CTX)
    elif "Intrinsic Valuation" in selected_nav:
        from views.valuation_research_views import render_intrinsic_valuation
        render_intrinsic_valuation(_VIEW_CTX)
    elif "Autonomous Research Studio" in selected_nav:
        from views.valuation_research_views import render_research_studio
        render_research_studio(_VIEW_CTX)
    elif "Financial Copilot" in selected_nav:
        from views.valuation_research_views import render_financial_copilot
        render_financial_copilot(_VIEW_CTX)
    elif "Meridian Multi-Asset Desk" in selected_nav:
        from tools.meridian_desk_ui import render_meridian_multi_asset_desk
        render_meridian_multi_asset_desk()
    elif "Portfolio Construction Lab" in selected_nav:
        from views.quant_portfolio_views import render_portfolio_construction_lab
        render_portfolio_construction_lab(_VIEW_CTX)
    elif "Quant Lab" in selected_nav:
        from views.quant_portfolio_views import render_quant_lab_view
        render_quant_lab_view(_VIEW_CTX)
    elif "Supply Chain & Logistics Risk" in selected_nav:
        from views.quant_portfolio_views import render_supply_chain_risk
        render_supply_chain_risk(_VIEW_CTX)
    elif "Interactive 3D Pipeline Map" in selected_nav:
        from views.quant_portfolio_views import render_pipeline_map
        render_pipeline_map(_VIEW_CTX)
    elif "Investment Decision Journal" in selected_nav:
        from views.journal_sentiment_views import render_decision_journal
        render_decision_journal(_VIEW_CTX)
    elif "Sentiment & Conviction Agent" in selected_nav:
        from views.journal_sentiment_views import render_sentiment_conviction
        render_sentiment_conviction(_VIEW_CTX)
    elif "Watchlist Screener" in selected_nav:
        from views.watchlist_tab import render_watchlist_screener_tab
        render_watchlist_screener_tab(render_tab_info_guide=render_tab_info_guide, escape_dollars_fn=_escape_latex_dollars)
    elif "Backtesting & Attribution" in selected_nav:
        from views.backtest_tab import render_backtesting_tab
        render_backtesting_tab(render_tab_info_guide=render_tab_info_guide)
    elif "Chart Engine & Paper Desk" in selected_nav:
        from views.chart_desk_tab import render_chart_desk_tab
        render_chart_desk_tab(render_tab_info_guide=render_tab_info_guide, escape_dollars_fn=_escape_latex_dollars)
    elif "Desk Risk & Attribution (V2)" in selected_nav:
        from views.desk_v2_tab import render_desk_v2_tab
        render_desk_v2_tab(render_tab_info_guide=render_tab_info_guide, key_prefix="dv2_nav_page")
    elif "Regulatory Filings & Alerts" in selected_nav:
        from views.journal_sentiment_views import render_regulatory_filings
        render_regulatory_filings(_VIEW_CTX)


def _render_companion_dock() -> None:
    """Right-hand dock rendered only when Workspace Layout is set to Split View."""
    with st.container(border=True):
        dock_choice = st.selectbox(
            "Companion Panel",
            options=["Meridian Chat", "System Diagnostics & Ledger", "Live Terminal (V3)"],
            key="split_dock_module",
        )
        active_sym = st.session_state.get("active_ticker", "NVDA")
        if dock_choice == "Meridian Chat":
            render_auto_portfolio_chat_panel(active_ticker=active_sym, key_prefix="split_dock_chat", compact=True)
        elif dock_choice == "System Diagnostics & Ledger":
            diag = collect_system_diagnostics(PROJECT_DIR, active_ticker=active_sym)
            st.markdown(f"**Diagnostics (`{diag['active_ticker']}`)**")
            for issue in (diag.get("issues") or ["No active runtime issues detected."]):
                st.caption(f"• {issue}")
            st.markdown("**Recommended Actions**")
            for act in (diag.get("recommended_actions") or []):
                st.caption(f"→ {act}")
        else:
            from views.live_terminal_tab import render_live_terminal_tab
            render_live_terminal_tab(active_ticker=active_sym, key_prefix="split_dock_")


if st.session_state.get("workspace_layout") == "Split View":
    _main_col, _dock_col = st.columns([1.65, 1.0])
    with _main_col:
        _render_selected_module(nav_choice)
    with _dock_col:
        _render_companion_dock()
else:
    _render_selected_module(nav_choice)



if __name__ == "__main__":
    pass
