"""
views/india_kite_tab.py - Zerodha Kite CLI & 24/7 Hybrid Indian Markets Tab
Integrates live Zerodha Kite CLI telemetry, 24/7 NSE/BSE yfinance fallback quotes,
offline instrument search, NFO/BFO Option Chain Explorer, portfolio/margins/MF views,
and strictly dry-run order preview + Indian statutory charge calculator.
"""

from __future__ import annotations

import datetime
import html
from typing import Any, Callable, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from tools.ui_components import render_stat_card

IST_TZ = ZoneInfo("Asia/Kolkata")
DEFAULT_OPTION_UNDERLYINGS: tuple[str, ...] = ("NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX")
KITE_LOGIN_INSTRUCTION = (
    "Run `kite auth login` in your local terminal to authenticate Zerodha Kite "
    "for live quotes, NFO/BFO option chains, and portfolio sync."
)


def _fallback_ist_market_clock(now: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    """Local IST market clock fallback when tools.india_market is unavailable."""
    dt = now.astimezone(IST_TZ) if now is not None else datetime.datetime.now(IST_TZ)
    hhmm = (dt.hour, dt.minute)
    if dt.weekday() >= 5:
        session = "CLOSED"
        is_open = False
    elif (9, 0) <= hhmm < (9, 15):
        session = "PRE_OPEN"
        is_open = True
    elif (9, 15) <= hhmm <= (15, 30):
        session = "REGULAR"
        is_open = True
    else:
        session = "CLOSED"
        is_open = False
    return {
        "is_open": is_open,
        "session": session,
        "ist_time": dt.strftime("%Y-%m-%d %H:%M:%S IST"),
    }


def _load_india_market_helpers() -> tuple[Any, Any, Sequence[str], Any]:
    """Lazily import Phase 1 & Phase 2 modules to avoid hard import coupling."""
    from tools.kite_cli_client import KiteCLIClient, KiteCLIError
    from tools.india_market import (
        INDIA_DEFAULT_WATCHLIST,
        HybridIndiaMarketService,
        is_india_market_open,
    )

    return KiteCLIClient, KiteCLIError, INDIA_DEFAULT_WATCHLIST, (HybridIndiaMarketService, is_india_market_open)


def get_kite_ui_status(
    client: Any = None,
    market_service: Any = None,
) -> Dict[str, Any]:
    """
    Pure, testable helper returning sanitized Kite CLI & Indian market status:
    installed, version, session_active, mode, ist_market, login_hint.
    Never reads or exposes credentials.
    """
    installed = False
    version: Optional[str] = None
    session_active = False
    ist_market: Optional[Dict[str, Any]] = None
    svc_status: Dict[str, Any] = {}
    error_msg = ""

    try:
        if client is None:
            from tools.kite_cli_client import KiteCLIClient

            client = KiteCLIClient()
    except Exception as exc:
        error_msg = str(exc)

    try:
        if market_service is None:
            from tools.india_market import HybridIndiaMarketService

            market_service = HybridIndiaMarketService(kite_client=client)
    except Exception as exc:
        if not error_msg:
            error_msg = str(exc)

    if client is not None:
        try:
            installed = bool(client.is_installed())
        except Exception as exc:
            error_msg = str(exc)
        if installed:
            try:
                version = client.version()
            except Exception:
                version = None

    if market_service is not None:
        try:
            raw_status = market_service.status()
            if isinstance(raw_status, dict):
                svc_status = raw_status
        except Exception as exc:
            if not error_msg:
                error_msg = str(exc)

    if "installed" in svc_status:
        installed = bool(svc_status["installed"])
    if svc_status.get("version") and not version:
        version = str(svc_status["version"])

    if "session_active" in svc_status:
        session_active = bool(svc_status["session_active"])
    elif client is not None and installed:
        try:
            doc = client.doctor(no_live=True)
            if isinstance(doc, dict):
                session_active = bool(doc.get("ok") or doc.get("session_active"))
                if not version and doc.get("version"):
                    version = str(doc["version"])
        except Exception:
            session_active = False

    if isinstance(svc_status.get("ist_market"), dict):
        ist_market = dict(svc_status["ist_market"])
    else:
        try:
            from tools.india_market import is_india_market_open

            ist_market = is_india_market_open()
        except Exception:
            ist_market = _fallback_ist_market_clock()

    mode = "Live Kite" if session_active else "24/7 Public NSE/BSE Fallback"
    login_hint = "" if session_active else KITE_LOGIN_INSTRUCTION

    return {
        "installed": installed,
        "version": version,
        "session_active": session_active,
        "mode": mode,
        "ist_market": ist_market,
        "login_hint": login_hint,
        "error": error_msg,
    }


def _status_pill_html(label: str, tone: str = "green") -> str:
    palette = {
        "green": ("rgba(16,185,129,0.14)", "rgba(16,185,129,0.38)", "#10B981"),
        "amber": ("rgba(245,158,11,0.14)", "rgba(245,158,11,0.38)", "#F59E0B"),
        "red": ("rgba(244,63,94,0.14)", "rgba(244,63,94,0.38)", "#F43F5E"),
        "blue": ("rgba(41,151,255,0.14)", "rgba(41,151,255,0.38)", "#38BDF8"),
        "slate": ("rgba(148,163,184,0.14)", "rgba(148,163,184,0.35)", "#94A3B8"),
    }
    bg, border, fg = palette.get(tone, palette["slate"])
    safe_label = html.escape(str(label))
    return (
        f'<span style="display:inline-flex;align-items:center;gap:6px;padding:4px 10px;'
        f'border-radius:9999px;background:{bg};border:1px solid {border};color:{fg};'
        f'font-size:0.74rem;font-weight:600;font-family:var(--font-mono);margin-right:6px;">'
        f"{safe_label}</span>"
    )


def _fmt_inr(value: Any, decimals: int = 2) -> str:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"₹{num:,.{decimals}f}"


def build_watchlist_dataframe(
    quotes_map: Dict[str, Dict[str, Any]],
    symbols: Optional[Sequence[str]] = None,
) -> pd.DataFrame:
    """Format Indian watchlist quotes in INR for Streamlit dataframe display."""
    ordered = list(symbols) if symbols is not None else list(quotes_map.keys())
    rows: List[Dict[str, Any]] = []
    for sym in ordered:
        q = quotes_map.get(sym) or {}
        ltp = q.get("last_price")
        chg_pct = q.get("change_pct")
        vol = q.get("volume")
        rows.append(
            {
                "Symbol": str(q.get("kite_symbol") or q.get("symbol") or sym),
                "LTP (₹)": _fmt_inr(ltp) if ltp is not None else "—",
                "Change %": f"{float(chg_pct):+.2f}%" if chg_pct is not None else "—",
                "Volume": f"{int(float(vol)):,}" if vol is not None else "—",
                "Source": str(q.get("source") or "unavailable"),
            }
        )
    return pd.DataFrame(rows)


def build_option_chain_dataframe(chain_payload: Dict[str, Any]) -> pd.DataFrame:
    """Convert Kite CLI `options chain` payload rows into a Call/Strike/Put table."""
    raw_rows = chain_payload.get("rows") or []
    records: List[Dict[str, Any]] = []
    for row in raw_rows:
        call = row.get("call") or {}
        put = row.get("put") or {}
        strike = row.get("strike")
        strike_lbl = f"{float(strike):,.2f} ★" if row.get("atm") and strike is not None else (
            f"{float(strike):,.2f}" if strike is not None else "—"
        )
        records.append(
            {
                "Call OI": int(call["oi"]) if call.get("oi") is not None else 0,
                "Call Bid (₹)": call.get("bid") if call.get("bid") is not None else "—",
                "Call Ask (₹)": call.get("ask") if call.get("ask") is not None else "—",
                "Call LTP (₹)": call.get("last_price") if call.get("last_price") is not None else "—",
                "Strike": strike_lbl,
                "Put LTP (₹)": put.get("last_price") if put.get("last_price") is not None else "—",
                "Put Bid (₹)": put.get("bid") if put.get("bid") is not None else "—",
                "Put Ask (₹)": put.get("ask") if put.get("ask") is not None else "—",
                "Put OI": int(put["oi"]) if put.get("oi") is not None else 0,
            }
        )
    return pd.DataFrame(records)


def run_dry_run_order_and_charges(
    client: Any,
    *,
    exchange: str,
    tradingsymbol: str,
    transaction_type: str,
    order_type: str,
    quantity: int,
    product: str = "CNC",
    price: Optional[float] = None,
    trigger_price: Optional[float] = None,
    validity: str = "DAY",
    variety: str = "regular",
) -> Dict[str, Any]:
    """
    Strictly DRY-RUN ONLY order preview + Indian margin & statutory charge calculation.
    Live order submission is strictly prohibited in this module.
    """
    clean_exch = str(exchange or "NSE").strip().upper()
    clean_sym = str(tradingsymbol or "").strip().upper()
    clean_tx = str(transaction_type or "BUY").strip().upper()
    clean_ot = str(order_type or "LIMIT").strip().upper()
    clean_prod = str(product or "CNC").strip().upper()
    clean_qty = max(1, int(quantity))

    order_spec: Dict[str, Any] = {
        "exchange": clean_exch,
        "tradingsymbol": clean_sym,
        "transaction_type": clean_tx,
        "variety": str(variety or "regular").strip().lower(),
        "product": clean_prod,
        "order_type": clean_ot,
        "quantity": clean_qty,
        "price": float(price or 0.0),
        "trigger_price": float(trigger_price or 0.0),
    }

    preview: Optional[Dict[str, Any]] = None
    margins: Any = None
    charges: Any = None
    errors: List[str] = []

    try:
        preview = client.preview_order(
            exchange=clean_exch,
            tradingsymbol=clean_sym,
            transaction_type=clean_tx,
            order_type=clean_ot,
            quantity=clean_qty,
            product=clean_prod,
            price=price if price and price > 0 else None,
            trigger_price=trigger_price if trigger_price and trigger_price > 0 else None,
            validity=validity,
            variety=str(variety or "regular").strip().lower(),
        )
    except Exception as exc:
        errors.append(f"Order dry-run preview unavailable: {exc}")

    try:
        margins = client.calculate_order_margins([order_spec])
    except Exception as exc:
        errors.append(f"Margin calculation unavailable: {exc}")

    try:
        charges = client.calculate_order_charges([order_spec])
    except Exception as exc:
        errors.append(f"Statutory charge calculation unavailable: {exc}")

    return {
        "ok": preview is not None and not errors,
        "dry_run_only": True,
        "order_spec": order_spec,
        "preview": preview,
        "margins": margins,
        "charges": charges,
        "errors": errors,
    }


@st.cache_data(ttl=20, show_spinner=False)
def _cached_india_watchlist_quotes(symbols_tuple: tuple[str, ...], mode_key: str) -> Dict[str, Dict[str, Any]]:
    from tools.india_market import HybridIndiaMarketService

    svc = HybridIndiaMarketService()
    return svc.get_batch_quotes(list(symbols_tuple))


def render_india_kite_tab(
    render_tab_info_guide: Optional[Callable[..., Any]] = None,
    client: Any = None,
    market_service: Any = None,
) -> Dict[str, Any]:
    """Render the Indian Markets & Zerodha Kite Terminal tab inside Meridian."""
    _, _, default_watchlist, (hybrid_cls, _) = _load_india_market_helpers()
    if client is None:
        from tools.kite_cli_client import KiteCLIClient

        client = KiteCLIClient()
    if market_service is None:
        market_service = hybrid_cls(kite_client=client)

    h_col, info_col = st.columns([5.2, 0.8])
    with h_col:
        st.markdown(
            "<h2 class='header-style'>🇮🇳 Indian Markets & Zerodha Kite</h2>",
            unsafe_allow_html=True,
        )
        st.markdown(
            "<div class='meridian-intro'>24/7 Hybrid NSE/BSE/NFO intelligence powered by Zerodha Kite CLI "
            "with automatic public NSE/BSE fallback, offline instrument search, option chain PCR ladder, "
            "portfolio & mutual fund sync, and strictly dry-run statutory charge simulation.</div>",
            unsafe_allow_html=True,
        )
    with info_col:
        if callable(render_tab_info_guide):
            render_tab_info_guide(
                title="Indian Markets & Zerodha Kite",
                purpose="Inspect Indian equities, indices, NFO/BFO option chains, Zerodha portfolio/margins/MF holdings, and simulate dry-run orders with statutory NSE/BSE charges.",
                capabilities=[
                    "24/7 Hybrid NSE/BSE quotes (Live Kite when logged in, yfinance fallback otherwise)",
                    "Offline Kite instrument master & blue-chip catalog search",
                    "Live NFO/BFO Option Chain Explorer with ATM highlighting and Put-Call Ratio (PCR)",
                    "Read-only Zerodha Holdings (incl. MTF), Net/Day Positions, Margins, and Mutual Funds/SIPs",
                    "Strictly Dry-Run Order Preview & Indian Statutory Charge Calculator (STT, SEBI, stamp duty, GST)",
                ],
                use_case="Pre-trade analysis, option chain OI/PCR inspection, and exact brokerage/statutory cost estimation before placing orders via your own terminal.",
                methodology="Subprocess `--json` Kite CLI integration (`stdin=DEVNULL`, never storing passwords/2FA or executing live orders from UI) paired with IST (UTC+5:30) market clock.",
                provenance_tag="READ-ONLY + DRY-RUN ONLY",
            )

    # =========================================================================
    # 1. CONNECTION & IST MARKET STATUS BANNER
    # =========================================================================
    status = get_kite_ui_status(client=client, market_service=market_service)
    ist = status.get("ist_market") or _fallback_ist_market_clock()
    ist_session = str(ist.get("session") or "CLOSED")
    ist_time = str(ist.get("ist_time") or "")
    session_active = bool(status.get("session_active"))
    installed = bool(status.get("installed"))
    version_lbl = status.get("version") or ("Installed" if installed else "Not Installed")

    sess_pill = _status_pill_html(
        f"KITE: {'LIVE KITE' if session_active else '24/7 PUBLIC NSE/BSE FALLBACK'}",
        "green" if session_active else "amber",
    )
    ver_pill = _status_pill_html(
        f"CLI: {version_lbl}",
        "blue" if installed else "red",
    )
    ist_tone = "green" if ist_session == "REGULAR" else ("amber" if ist_session == "PRE_OPEN" else "slate")
    ist_pill = _status_pill_html(
        f"IST MARKET: {ist_session} ({ist_time})",
        ist_tone,
    )

    st.markdown(
        f"""
        <div class="mac-window" style="margin-bottom: 1rem;">
            <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
                <div>{sess_pill}{ver_pill}{ist_pill}</div>
                <div style="font-size:0.76rem; color:#94A3B8; font-family:var(--font-mono);">
                    Safety: Read-Only & Dry-Run Only · Never asks for password/2FA
                </div>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    if not session_active:
        st.info(
            f"**24/7 Public NSE/BSE Fallback Active.** {KITE_LOGIN_INSTRUCTION} "
            "(Meridian never prompts for your Zerodha password, PIN, or 2FA code.)"
        )

    # Top KPI Stat Cards
    k1, k2, k3, k4 = st.columns(4)
    with k1:
        st.markdown(
            render_stat_card(
                "Data Mode",
                status["mode"],
                "Kite + yfinance 24/7" if not session_active else "Zerodha Kite Live",
                icon="🛰️",
                is_positive=session_active,
            ),
            unsafe_allow_html=True,
        )
    with k2:
        st.markdown(
            render_stat_card(
                "IST Exchange Session",
                ist_session,
                ist_time or "Asia/Kolkata",
                icon="🕒",
                is_positive=bool(ist.get("is_open")),
            ),
            unsafe_allow_html=True,
        )
    with k3:
        st.markdown(
            render_stat_card(
                "Kite CLI Binary",
                str(version_lbl),
                "Ready" if installed else "Install kite.exe",
                icon="⚡",
                is_positive=installed,
            ),
            unsafe_allow_html=True,
        )
    with k4:
        st.markdown(
            render_stat_card(
                "Execution Guard",
                "DRY-RUN ONLY",
                "Live execution disabled in UI",
                icon="🛡️",
                is_positive=True,
            ),
            unsafe_allow_html=True,
        )

    st.markdown("<div style='height: 0.75rem;'></div>", unsafe_allow_html=True)

    # =========================================================================
    # 2. INDIAN MARKET WATCHLIST & OFFLINE INSTRUMENT SEARCH
    # =========================================================================
    st.markdown("### 📊 Indian Market Watchlist & Offline Instrument Search")
    wl_col, srch_col = st.columns([3.2, 2.3])

    with wl_col:
        w_head, w_btn = st.columns([3.5, 1.2])
        with w_head:
            st.caption("Default NSE Watchlist (`INDIA_DEFAULT_WATCHLIST`) — Quotes in Indian Rupees (₹)")
        with w_btn:
            if st.button("🔄 Refresh Quotes", key="kite_refresh_wl_btn", width="stretch"):
                try:
                    _cached_india_watchlist_quotes.clear()
                except Exception:
                    pass
                st.rerun()

        try:
            quotes_map = _cached_india_watchlist_quotes(
                tuple(default_watchlist),
                "live" if session_active else "fallback",
            )
            wl_df = build_watchlist_dataframe(quotes_map, symbols=default_watchlist)
            st.dataframe(wl_df, width="stretch", hide_index=True)
        except Exception as exc:
            st.warning(f"Watchlist quote fetch degraded: {exc}")

    with srch_col:
        st.caption("Instrument Search (Offline Kite Master / Blue-Chip Fallback)")
        sc1, sc2 = st.columns([2.2, 1.1])
        with sc1:
            search_q = st.text_input(
                "Search NSE / BSE / NFO",
                value="TCS",
                placeholder="e.g. RELIANCE, INFY, NIFTY",
                key="kite_inst_search_q",
            )
        with sc2:
            search_exch = st.selectbox(
                "Exchange",
                options=["NSE", "BSE", "NFO", "BFO", "MCX", "ALL"],
                index=0,
                key="kite_inst_search_exch",
            )
        exch_arg = None if search_exch == "ALL" else search_exch
        try:
            matches = market_service.search_instruments(search_q, exchange=exch_arg, limit=15)
            if matches:
                st.dataframe(pd.DataFrame(matches), width="stretch", hide_index=True)
            else:
                st.info("No matching instruments found.")
        except Exception as exc:
            st.warning(f"Instrument search unavailable: {exc}")

    st.divider()

    # =========================================================================
    # 3. LIVE OPTION CHAIN EXPLORER (NFO / BFO)
    # =========================================================================
    st.markdown("### 🎯 Live Option Chain Explorer (NFO / BFO)")
    oc1, oc2, oc3, oc4 = st.columns([1.4, 1.4, 1.2, 1.0])
    with oc1:
        oc_underlying = st.selectbox(
            "Underlying Index",
            options=list(DEFAULT_OPTION_UNDERLYINGS),
            index=0,
            key="kite_oc_underlying",
        )
    with oc2:
        oc_strikes = st.slider(
            "Strike Window (± ATM)",
            min_value=3,
            max_value=25,
            value=10,
            step=1,
            key="kite_oc_strikes",
        )
    with oc3:
        oc_expiry = st.text_input(
            "Expiry (Optional YYYY-MM-DD)",
            value="",
            placeholder="nearest",
            key="kite_oc_expiry",
        ).strip() or None
    with oc4:
        st.write("")
        oc_fetch = st.button("Load Option Chain", key="kite_oc_load_btn", width="stretch")

    if not session_active:
        st.info(
            f"Live NFO/BFO option chains require an authenticated Zerodha Kite session. "
            f"{KITE_LOGIN_INSTRUCTION}"
        )
    else:
        if oc_fetch or st.session_state.get("kite_oc_auto_loaded", True):
            try:
                chain_data = market_service.get_option_chain(
                    underlying=oc_underlying,
                    expiry=oc_expiry,
                    strikes=int(oc_strikes),
                )
                if chain_data.get("needs_login") or chain_data.get("ok") is False:
                    st.info(chain_data.get("hint") or KITE_LOGIN_INSTRUCTION)
                else:
                    spot_v = chain_data.get("spot")
                    pcr_v = chain_data.get("window_pcr")
                    exp_v = chain_data.get("expiry") or "nearest"
                    m1, m2, m3 = st.columns(3)
                    m1.metric("Spot Price", _fmt_inr(spot_v) if spot_v is not None else "—")
                    m2.metric("Window PCR (Put/Call OI)", f"{float(pcr_v):.3f}" if pcr_v is not None else "—")
                    m3.metric("Expiry", str(exp_v))
                    oc_df = build_option_chain_dataframe(chain_data)
                    if not oc_df.empty:
                        st.dataframe(oc_df, width="stretch", hide_index=True)
                    else:
                        st.info("Option chain returned zero strike rows.")
            except Exception as exc:
                st.warning(f"Option chain unavailable: {exc}")

    st.divider()

    # =========================================================================
    # 4. ZERODHA PORTFOLIO, MARGINS & MUTUAL FUNDS
    # =========================================================================
    st.markdown("### 💼 Zerodha Portfolio, Margins & Mutual Funds")
    if not session_active:
        st.info(
            f"Zerodha Holdings (including MTF), Net/Day Positions, Equity/Commodity Margins, "
            f"and Mutual Fund SIPs will populate automatically once authenticated. {KITE_LOGIN_INSTRUCTION}"
        )
    else:
        pf_tab, pos_tab, mar_tab, mf_tab = st.tabs(
            ["📦 Holdings (incl. MTF)", "📈 Net & Day Positions", "💰 Equity & Commodity Margins", "🏦 Mutual Funds & SIPs"]
        )
        with pf_tab:
            try:
                holdings = client.get_holdings() or []
                if holdings:
                    st.dataframe(pd.DataFrame(holdings), width="stretch", hide_index=True)
                else:
                    st.info("No equity/MTF holdings found in Zerodha account.")
            except Exception as exc:
                st.warning(f"Holdings unavailable: {exc}")

        with pos_tab:
            try:
                if hasattr(client, "get_positions_raw"):
                    pos_raw = client.get_positions_raw() or {}
                    net_rows = pos_raw.get("net") or []
                    day_rows = pos_raw.get("day") or []
                else:
                    net_rows = client.get_positions() or []
                    day_rows = []
                p_c1, p_c2 = st.columns(2)
                with p_c1:
                    st.caption("Net Positions")
                    if net_rows:
                        st.dataframe(pd.DataFrame(net_rows), width="stretch", hide_index=True)
                    else:
                        st.info("No net positions.")
                with p_c2:
                    st.caption("Day Positions")
                    if day_rows:
                        st.dataframe(pd.DataFrame(day_rows), width="stretch", hide_index=True)
                    else:
                        st.info("No intraday positions.")
            except Exception as exc:
                st.warning(f"Positions unavailable: {exc}")

        with mar_tab:
            try:
                margins = client.get_margins() or {}
                eq_m = margins.get("equity") or {}
                com_m = margins.get("commodity") or {}
                mc1, mc2 = st.columns(2)
                with mc1:
                    st.metric("Equity Net Margin", _fmt_inr(eq_m.get("net")))
                    st.json(eq_m)
                with mc2:
                    st.metric("Commodity Net Margin", _fmt_inr(com_m.get("net")))
                    st.json(com_m)
            except Exception as exc:
                st.warning(f"Margins unavailable: {exc}")

        with mf_tab:
            try:
                mf_h = client.get_mf_holdings() or []
                mf_s = client.get_mf_sips() or []
                mf_c1, mf_c2 = st.columns(2)
                with mf_c1:
                    st.caption("Mutual Fund Holdings")
                    if mf_h:
                        st.dataframe(pd.DataFrame(mf_h), width="stretch", hide_index=True)
                    else:
                        st.info("No Mutual Fund holdings.")
                with mf_c2:
                    st.caption("Active Mutual Fund SIPs")
                    if mf_s:
                        st.dataframe(pd.DataFrame(mf_s), width="stretch", hide_index=True)
                    else:
                        st.info("No active Mutual Fund SIPs.")
            except Exception as exc:
                st.warning(f"Mutual fund data unavailable: {exc}")

    st.divider()

    # =========================================================================
    # 5. DRY-RUN ORDER PREVIEW & INDIAN STATUTORY CHARGE CALCULATOR
    # =========================================================================
    st.markdown("### 🧮 Dry-Run Order Preview & Indian Statutory Charge Calculator")
    st.caption(
        "Strictly **DRY-RUN ONLY** — calls `preview_order()`, `calculate_order_margins()`, and "
        "`calculate_order_charges()`. Live order execution is disabled in the UI."
    )

    d1, d2, d3, d4 = st.columns(4)
    with d1:
        dr_exch = st.selectbox("Exchange", ["NSE", "BSE", "NFO", "BFO"], key="kite_dr_exch")
        dr_sym = st.text_input("Tradingsymbol", value="INFY", key="kite_dr_sym").strip().upper()
    with d2:
        dr_tx = st.selectbox("Transaction Type", ["BUY", "SELL"], key="kite_dr_tx")
        dr_ot = st.selectbox("Order Type", ["LIMIT", "MARKET", "SL", "SL-M"], key="kite_dr_ot")
    with d3:
        dr_prod = st.selectbox("Product", ["CNC", "MIS", "NRML"], key="kite_dr_prod")
        dr_qty = st.number_input("Quantity", min_value=1, max_value=100000, value=1, step=1, key="kite_dr_qty")
    with d4:
        dr_price = st.number_input("Limit Price (₹)", min_value=0.0, value=1500.0, step=1.0, key="kite_dr_price")
        dr_trig = st.number_input("Trigger Price (₹, SL/SL-M)", min_value=0.0, value=0.0, step=1.0, key="kite_dr_trig")

    if st.button("🔍 Simulate Dry-Run Order & Statutory Charges", key="kite_dr_submit", type="primary"):
        sim_res = run_dry_run_order_and_charges(
            client,
            exchange=dr_exch,
            tradingsymbol=dr_sym,
            transaction_type=dr_tx,
            order_type=dr_ot,
            quantity=int(dr_qty),
            product=dr_prod,
            price=float(dr_price) if dr_ot in ("LIMIT", "SL") and dr_price > 0 else None,
            trigger_price=float(dr_trig) if dr_ot in ("SL", "SL-M") and dr_trig > 0 else None,
        )
        st.session_state["kite_last_dry_run"] = sim_res

    last_sim = st.session_state.get("kite_last_dry_run")
    if last_sim:
        if last_sim.get("errors"):
            for err in last_sim["errors"]:
                st.warning(err)
        sc_a, sc_b, sc_c = st.columns(3)
        with sc_a:
            st.markdown("**Dry-Run Request Payload**")
            st.json(last_sim.get("preview") or last_sim.get("order_spec"))
        with sc_b:
            st.markdown("**Required Margins (₹)**")
            st.json(last_sim.get("margins") or {"note": "Requires active Kite session"})
        with sc_c:
            st.markdown("**Indian Statutory Charges (₹)**")
            st.json(last_sim.get("charges") or {"note": "Requires active Kite session"})

    return {
        "rendered": True,
        "status": status,
        "session_active": session_active,
        "dry_run_only": True,
    }
