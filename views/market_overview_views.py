"""
views/market_overview_views.py
Domain 1 view renderers: Executive Summary, My Portfolio & Positions,
Coverage & Screening, and Market Terminal & Charts.
"""

from __future__ import annotations

import datetime
import html
import os
from typing import Any, Dict

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st
import streamlit.components.v1 as components

from tools.broker_client import ExecutionCostModel
from tools.fill_model import RealisticFillModel
from tools.meridian_desk_ui import resolve_and_fetch_live_asset
from tools.paper_trading import get_paper_trading_engine
from tools.ticker_search import (
    add_to_watchlist,
    lookup_primary_ticker,
    remove_from_watchlist,
    reset_watchlist,
)
from tools.tradingview import (
    format_tradingview_symbol,
    render_tradingview_advanced_chart,
    render_tradingview_financials,
    render_tradingview_technical_analysis,
)


def render_executive_summary(ctx: Dict[str, Any]) -> None:
    PROJECT_DIR = ctx["PROJECT_DIR"]
    _render_stock_liquidity_strip = ctx["_render_stock_liquidity_strip"]
    render_tab_info_guide = ctx["render_tab_info_guide"]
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
                if st.button("💼 View My Portfolio & Positions", key="btn_goto_my_portfolio", width="stretch"):
                    st.session_state["pending_page"] = "My Portfolio & Positions"
                    st.rerun()
            with nav_b2:
                if st.button("🌐 Multi-Asset Trading Desk ↗", key="btn_goto_desk_full", width="stretch"):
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
                if st.button("+ BUY (Long)", key="home_buy_action", width="stretch"):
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
                if st.button("- SELL (Short)", key="home_sell_action", width="stretch"):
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
                if st.button("Launch Module ↗", key=f"home_{target_page}", width="stretch"):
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
                        if st.button("Inspect", key=f"view_{entry.name}", width="stretch"):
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


def render_my_portfolio(ctx: Dict[str, Any]) -> None:
    _fmt_volume_compact = ctx["_fmt_volume_compact"]
    _refresh_live_market_caches = ctx["_refresh_live_market_caches"]
    _render_stock_liquidity_strip = ctx["_render_stock_liquidity_strip"]
    get_cached_fast_quotes = ctx["get_cached_fast_quotes"]
    render_tab_info_guide = ctx["render_tab_info_guide"]
    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">💼 My Portfolio & Active Positions Book</div>', unsafe_allow_html=True)
        st.markdown('<div class="meridian-intro">Real-time holdings tracker across Equities, Options, Futures & Crypto — supporting US Markets (USD / Alpaca) and Indian Markets (INR / NSE / BSE / Zerodha Kite CLI).</div>', unsafe_allow_html=True)
    with col_info:
        render_tab_info_guide(
            title="My Portfolio & Positions",
            purpose="Unified institutional portfolio blotter tracking invested capital, live mark-to-market return/loss, and closed trade performance across US and Indian desks.",
            capabilities=[
                "Dual Market Desk Switcher: US Equities (USD) and Indian NSE/BSE (INR)",
                "Total Invested cost basis vs current live Market Value",
                "Unrealized P&L and Realized Closed P&L with Zerodha/NSE & SEC TCA fees",
                "Per-position Open-Market Trading Volume and 1-click Close Deal",
                "Quick stock order execution with live volume liquidity preview"
            ],
            use_case="Inspect open risk exposure, monitor live return/loss across asset classes, and execute or close positions cleanly.",
            methodology="Unified state synchronized from `PaperTradingEngine` (`journal/paper_portfolio.json` for US, `journal/paper_portfolio_in.json` for India) with Kite CLI + Yahoo live pricing."
        )

    desk_choice = st.radio(
        "Active Paper Trading Market Desk",
        ["🇺🇸 US Market (USD / Alpaca)", "🇮🇳 Indian Market NSE/BSE (INR / Kite CLI)"],
        horizontal=True,
        key="pf_active_market_desk",
    )
    market_region = "IN" if "Indian Market" in desk_choice else "US"
    st.session_state["active_market_region"] = market_region

    pe_pf = get_paper_trading_engine(market_region=market_region)
    sess_info = (
        RealisticFillModel.compute_indian_market_session_info()
        if market_region == "IN"
        else RealisticFillModel.compute_us_market_session_info()
    )
    top_act1, top_act2 = st.columns([4.5, 1.5])
    with top_act1:
        if market_region == "IN":
            if sess_info.get("is_open"):
                st.success(
                    f"🟢 **NSE/BSE Indian Equity Market OPEN** (`{sess_info.get('ist_time_str')}`) · "
                    "INR Paper Desk Active (Zerodha CNC/MIS Statutory STT, NSE Txn, SEBI, Stamp Duty & GST Modeled)"
                )
            else:
                st.info(
                    f"🕒 **NSE/BSE Indian Equity Market CLOSED** (`{sess_info.get('ist_time_str')}` · Next Open: `{sess_info.get('next_open_ist')}`) · "
                    "Equity orders queue as `PENDING_OPEN` (or enable After-Hours Paper in Auto-Pilot to test immediately)."
                )
        elif sess_info.get("is_open"):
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
        if st.button("🔄 Refresh Live MTM Prices", key=f"btn_pf_refresh_mtm_{market_region}", type="primary", width="stretch"):
            _refresh_live_market_caches()
            pe_pf.mark_to_market()
            st.toast("✅ Portfolio marked to latest live market prices & brokerage lifecycle reconciled!", icon="🟢")
            st.rerun()

    if market_region == "IN":
        try:
            from tools.indian_market_intel import get_india_macro_pulse
            pulse = get_india_macro_pulse()
            pm = pulse.get("metrics") or {}
            p1, p2, p3, p4 = st.columns(4)
            n50 = pm.get("^NSEI") or {}
            bnk = pm.get("^NSEBANK") or {}
            vix = pm.get("^INDIAVIX") or {}
            p1.metric("NIFTY 50", f"{float(n50.get('price') or 0):,.2f}", f"{float(n50.get('change_pct') or 0):+.2f}%")
            p2.metric("BANK NIFTY", f"{float(bnk.get('price') or 0):,.2f}", f"{float(bnk.get('change_pct') or 0):+.2f}%")
            p3.metric("INDIA VIX", f"{float(vix.get('price') or 0):.2f}", f"{float(vix.get('change_pct') or 0):+.2f}%")
            p4.metric("India Macro Regime", str(pulse.get("regime", "BALANCED")).replace("_", " "))
        except Exception:
            pass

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

    if market_region == "IN":
        tab_autopilot, tab_blotter, tab_desk_v2, tab_kite_cli = st.tabs([
            "🤖 Auto-Pilot & Live Chart Monitor",
            "💼 Positions Blotter & Quick Trade",
            "🛡️ Desk Risk & Attribution (V2)",
            "🪔 Zerodha Kite CLI & Terminal",
        ])
    else:
        tab_autopilot, tab_blotter, tab_desk_v2 = st.tabs([
            "🤖 Auto-Pilot & Live Chart Monitor",
            "💼 Positions Blotter & Quick Trade",
            "🛡️ Desk Risk & Attribution (V2)",
        ])

    with tab_autopilot:
        from views.auto_portfolio_tab import render_auto_portfolio_monitor
        render_auto_portfolio_monitor(market_region=market_region)

    if market_region == "IN":
        with tab_kite_cli:
            from views.auto_portfolio_tab import render_kite_cli_terminal_tab
            render_kite_cli_terminal_tab(pe=pe_pf)

    with tab_desk_v2:
        from views.desk_v2_tab import render_desk_v2_tab
        render_desk_v2_tab(
            render_tab_info_guide=render_tab_info_guide,
            key_prefix="dv2_portfolio_subtab",
        )

    with tab_blotter:
        # Real-Life Brokerage Order Ticket (Market / Limit / Stop + Stop-Loss / Take-Profit Brackets)
        with st.expander("⚡ Brokerage Order Ticket (Market / Limit / Stop + SL/TP Brackets & Live Volume)", expanded=len(pf_open) == 0):
            qo1, qo2, qo3, qo4, qo5 = st.columns([1.2, 0.9, 0.9, 1.0, 1.0])
            default_sym_val = (
                st.session_state.get("active_ticker", "RELIANCE.NS")
                if (market_region == "IN" and str(st.session_state.get("active_ticker", "")).endswith((".NS", ".BO")))
                else ("RELIANCE.NS" if market_region == "IN" else st.session_state.get("active_ticker", "NVDA"))
            )
            with qo1:
                pf_order_sym = st.text_input("Ticker", value=default_sym_val, key=f"pf_quick_sym_{market_region}").strip().upper()
            with qo2:
                pf_order_side = st.selectbox("Side", ["BUY", "SELL"], key=f"pf_quick_side_{market_region}")
            with qo3:
                pf_order_qty = st.number_input("Quantity", min_value=0.01, max_value=50000.0, value=10.0, step=1.0, key=f"pf_quick_qty_{market_region}")
            with qo4:
                pf_order_asset = st.selectbox("Asset Class", ["Equities"] if market_region == "IN" else ["Equities", "Crypto"], key=f"pf_quick_asset_{market_region}")
            with qo5:
                pf_order_type = st.selectbox("Order Type", ["Market", "Limit", "Stop"], key=f"pf_quick_otype_{market_region}")

            ob1, ob2, ob3, ob4 = st.columns([1.1, 1.1, 1.1, 2.2])
            with ob1:
                pf_trigger_px = st.number_input(
                    f"Limit / Stop Price ({pf_curr})",
                    min_value=0.0,
                    value=0.0,
                    step=0.5,
                    disabled=(pf_order_type == "Market"),
                    key=f"pf_quick_trigger_px_{market_region}",
                    help="Used when Order Type is Limit or Stop.",
                )
            with ob2:
                pf_sl_px = st.number_input(f"Stop-Loss ({pf_curr} optional)", min_value=0.0, value=0.0, step=0.5, key=f"pf_quick_sl_px_{market_region}")
            with ob3:
                pf_tp_px = st.number_input(f"Take-Profit ({pf_curr} optional)", min_value=0.0, value=0.0, step=0.5, key=f"pf_quick_tp_px_{market_region}")
            with ob4:
                pf_order_thesis = st.text_input("Investment Thesis", value=f"Portfolio {pf_order_side.lower()} allocation in {pf_order_sym}", key=f"pf_quick_thesis_{market_region}")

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
                    market_region=market_region,
                    symbol=pf_order_sym,
                )
                _disp_c = html.escape(pf_curr)
                st.caption(
                    f"Est. Fill Notional: **{_disp_c}{float(pf_order_qty) * _ref_px:,.2f}** · "
                    f"Est. Slippage + Statutory Fees: **{_disp_c}{_est_tca['total_friction_usd']:,.2f}** ({_est_tca['friction_basis_points']:.1f} bps · "
                    f"Fees/Tax: {_disp_c}{_est_tca['commission_and_clearing_fees_usd']:,.2f}, Half-Spread: {_disp_c}{_est_tca['half_spread_cost_usd']:,.2f}, Impact: {_disp_c}{_est_tca['market_impact_slippage_usd']:,.2f})"
                )
            if pf_order_asset == "Equities" and not sess_info.get("is_open"):
                _nxt_t = sess_info.get("next_open_ist") if market_region == "IN" else sess_info.get("next_open_et")
                _cur_t = sess_info.get("ist_time_str") if market_region == "IN" else sess_info.get("et_time_str")
                st.caption(f"🕒 Market currently closed (`{_cur_t}`). Order will reserve cash/margin and queue as `PENDING_OPEN` until `{_nxt_t}`.")

            if st.button(f"🟢 Submit {pf_order_type} {pf_order_side} {pf_order_qty:g} {pf_order_sym}", key=f"btn_pf_exec_stock_{market_region}", type="primary"):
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
            st.dataframe(pd.DataFrame(ord_rows), width="stretch", hide_index=True)
            for o in pf_open_orders:
                oid = o.get("order_id", "")
                oc1, oc2 = st.columns([5.0, 1.2])
                with oc1:
                    st.caption(f"`{oid}` · **{o.get('side')} {o.get('quantity', 0):g} {o.get('contract_symbol') or o.get('symbol')}** ({str(o.get('order_type', '')).upper()}) — {o.get('status_detail', o.get('status', ''))}")
                with oc2:
                    if st.button("❌ Cancel Order", key=f"pf_cancel_{oid}", width="stretch"):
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
                width="stretch",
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
                st.dataframe(pd.DataFrame(deriv_rows), width="stretch", hide_index=True)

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
                    if st.button("🔴 Close Deal", key=f"pf_close_{p_id}", width="stretch"):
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
                st.plotly_chart(fig_alloc, width="stretch")
            with ch_c2:
                bar_syms = [r["Symbol"] for r in pos_table_rows]
                bar_pnls = [r["_raw_pnl"] for r in pos_table_rows]
                bar_clrs = ["#10B981" if v >= 0 else "#EF4444" for v in bar_pnls]
                fig_pnl_bar = go.Figure(data=[go.Bar(x=bar_syms, y=bar_pnls, marker_color=bar_clrs)])
                fig_pnl_bar.update_layout(title="Unrealized Return & Loss by Position ($)", yaxis_title="Unrealized P&L ($)", template="plotly_dark", height=320, margin=dict(l=20, r=20, t=40, b=20))
                st.plotly_chart(fig_pnl_bar, width="stretch")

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
                    st.plotly_chart(fig_mc_fan, width="stretch")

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
                    st.plotly_chart(fig_mc_hist, width="stretch")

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
                st.dataframe(pd.DataFrame(closed_rows), width="stretch", hide_index=True)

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
                st.dataframe(pd.DataFrame(ev_rows), width="stretch", hide_index=True)


def render_coverage_screening(ctx: Dict[str, Any]) -> None:
    get_shortlist_metrics_for_universe = ctx["get_shortlist_metrics_for_universe"]
    render_stat_card = ctx["render_stat_card"]
    render_tab_info_guide = ctx["render_tab_info_guide"]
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
                submit_add = st.form_submit_button("➕ Add Stock", type="primary", width="stretch")
            with col_btn_rst:
                st.write("")
                submit_rst = st.form_submit_button("🔄 Reset Universe", width="stretch")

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
            if st.button("❌ Remove from Watchlist", width="stretch"):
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

        st.dataframe(filtered_df, width="stretch", hide_index=True)

        col_csv, col_summary = st.columns([1, 3])
        with col_csv:
            csv_data = filtered_df.to_csv(index=False).encode('utf-8')
            st.download_button(
                label="📥 Export Scorecard (CSV)",
                data=csv_data,
                file_name=f"coverage_scorecard_{datetime.date.today().strftime('%Y%m%d')}.csv",
                mime="text/csv",
                width="stretch"
            )
    else:
        st.info("Watchlist is currently empty.")


def render_market_terminal(ctx: Dict[str, Any]) -> None:
    load_historical_prices = ctx["load_historical_prices"]
    render_stat_card = ctx["render_stat_card"]
    render_tab_info_guide = ctx["render_tab_info_guide"]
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
            if st.button(f"➕ Add {selected_ticker} to Watchlist", width="stretch"):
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
                st.info("External TradingView stream paused. View instant OHLCV candlestick & SMAs in the first tab, or enable TradingView embeds on the left.")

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
                st.plotly_chart(fig, width="stretch")
            else:
                st.warning(f"Price history unavailable for '{selected_ticker}'. Please verify the symbol.")
