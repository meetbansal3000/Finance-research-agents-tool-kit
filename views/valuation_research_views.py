"""
views/valuation_research_views.py
Domain 2 view renderers: Intrinsic Valuation (DCF), Autonomous Research Studio,
and Financial Copilot (with hoisted @st.cache_data probes).
"""

from __future__ import annotations

import datetime
import glob
import json
import os
import re
from typing import Any, Dict

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from tools.awesome_quant_catalog import get_awesome_quant_summary
from tools.calc.dcf import dcf, reverse_dcf
from tools.chartqa_connector import get_chartqa_status
from tools.deep_researcher_client import DeepResearcherClient
from tools.knowledge import LocalKnowledgeBase
from tools.nvidia_client import ACTIVE_MODELS, NvidiaNimClient
from tools.paper_trading import get_paper_trading_engine
from tools.r_bridge import RStudioBridge
from tools.ticker_search import lookup_primary_ticker


@st.cache_data(ttl=15, show_spinner=False)
def _cached_dr_probe(base_url: str):
    _c = DeepResearcherClient(base_url=base_url)
    _h = _c.check_health()
    _fd = _c.get_financial_datasets_status() if _h.get("reachable") else {"status": "offline"}
    return _h, _fd


@st.cache_data(ttl=600, show_spinner=False)
def _cached_aq_summary():
    return get_awesome_quant_summary(allow_remote=True)


@st.cache_data(ttl=600, show_spinner=False)
def _cached_chartqa_status():
    return get_chartqa_status()


def render_intrinsic_valuation(ctx: Dict[str, Any]) -> None:
    _sync_active_ticker = ctx["_sync_active_ticker"]
    get_cached_fast_quotes = ctx["get_cached_fast_quotes"]
    get_dcf_company_profile = ctx["get_dcf_company_profile"]
    load_historical_prices = ctx["load_historical_prices"]
    render_stat_card = ctx["render_stat_card"]
    render_tab_info_guide = ctx["render_tab_info_guide"]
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
                        width="stretch"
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
        verdict_desc = "Market price closely tracks projected fundamental cash flows (within +/-10% of par value). Neutral risk/reward."
    elif upside_pct >= -25.0:
        verdict_color = "#F97316"
        verdict_bg = "rgba(249, 115, 22, 0.12)"
        verdict_badge = "🔴 OVERVALUED / MULTIPLE COMPRESSION RISK"
        verdict_desc = f"Market price trades at a notable premium above DCF fair value ({currency_sym}{fair_val:,.2f}). Requires higher-than-modeled growth to justify current multiples."
    else:
        verdict_color = "#EF4444"
        verdict_bg = "rgba(239, 68, 68, 0.12)"
        verdict_badge = "🔴 SEVERE OVERVALUATION ALERT"
        verdict_desc = "Market price implies aggressive growth expectations that exceed conservative fundamental cash flow trajectories."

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

            st.plotly_chart(fig_candle, width="stretch")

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
            st.plotly_chart(fig_fcf, width="stretch")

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
            st.plotly_chart(fig_donut, width="stretch")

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
        st.dataframe(pd.DataFrame(schedule_rows), width="stretch", hide_index=True)

        col_dcf_dl1, _ = st.columns([1.5, 3])
        with col_dcf_dl1:
            dcf_csv = pd.DataFrame(schedule_rows).to_csv(index=False).encode("utf-8")
            st.download_button(
                label=f"📥 Export {custom_sym} Cash Flows (CSV)",
                data=dcf_csv,
                file_name=f"{custom_sym}_dcf_cash_flows_{datetime.date.today().isoformat()}.csv",
                mime="text/csv",
                width="stretch"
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
        st.plotly_chart(fig_heat, width="stretch")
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
            st.plotly_chart(fig_rev, width="stretch")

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
        if st.button("🧬 Run Stochastic Monte Carlo Valuation", key="btn_run_r_mc", width="stretch"):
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


def render_research_studio(ctx: Dict[str, Any]) -> None:
    PROJECT_DIR = ctx["PROJECT_DIR"]
    _escape_latex_dollars = ctx["_escape_latex_dollars"]
    _safe_subpath = ctx["_safe_subpath"]
    render_stat_card = ctx["render_stat_card"]
    render_tab_info_guide = ctx["render_tab_info_guide"]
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
        [
            d for d in glob.glob(os.path.join(reports_root_studio, "*_*"))
            if os.path.isdir(d) and not os.path.basename(d).startswith(("_", "."))
        ],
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

    _sec_ctx = st.session_state.get("voice_sector_context")
    if isinstance(_sec_ctx, dict) and _sec_ctx.get("tickers"):
        with st.container(border=True):
            st.caption(
                f"Sector Focus: **{_sec_ctx.get('sector_name', 'Sector')}** · Benchmark Leaders: "
                + ", ".join(f"`{s}`" for s in _sec_ctx["tickers"])
            )
            _sec_cols = st.columns(len(_sec_ctx["tickers"]))
            for _si, _ssym in enumerate(_sec_ctx["tickers"]):
                with _sec_cols[_si]:
                    if st.button(f"Focus {_ssym}", key=f"studio_sec_pick_{_ssym}", width="stretch"):
                        st.session_state["active_ticker"] = _ssym
                        st.rerun()

    col_r1, col_r2 = st.columns([2, 1])
    with col_r1:
        wl_opts = ["(Custom Input)"] + st.session_state["watchlist"]
        default_wl_idx = 0
        if st.session_state.get("active_ticker") in st.session_state["watchlist"]:
            default_wl_idx = wl_opts.index(st.session_state["active_ticker"])
        r_picked = st.selectbox("⭐ Quick Select from Coverage List", wl_opts, index=default_wl_idx)
        default_r = r_picked if r_picked != "(Custom Input)" else st.session_state.get("active_ticker", "AAPL")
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

    # Execution Button with Live Streaming Progress Box (also auto-runs on voice research trigger)
    _voice_auto_run = bool(st.session_state.pop("voice_auto_run_research", False))
    if st.button("🚀 Run Autonomous Committee Research", type="primary", width="stretch") or _voice_auto_run:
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
    dossier_names = [
        os.path.basename(d)
        for d in available_dossiers
        if os.path.isdir(d) and not os.path.basename(d).startswith(("_", "."))
    ]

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
                if st.button("🔄 Ingest All `/library` Docs", key="btn_kb_ingest_all", width="stretch"):
                    with st.spinner("Chunking and embedding documents from library/..."):
                        ing_res = kb.ingest_all_library()
                        st.success(f"Ingested: {ing_res}")
                        st.rerun()

            kb_q_col1, kb_q_col2 = st.columns([3, 1])
            with kb_q_col1:
                kb_query = st.text_input("Semantic Search Query", value="customer concentration segment revenue risk factors", key="kb_search_q")
            with kb_q_col2:
                kb_tkr = st.text_input("Filter Ticker (Optional)", value=st.session_state.get("active_ticker", ""), key="kb_search_tkr").strip().upper() or None

            if st.button("🔍 Search Primary Documents", key="btn_kb_search", width="stretch"):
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


def render_financial_copilot(ctx: Dict[str, Any]) -> None:
    PROJECT_DIR = ctx["PROJECT_DIR"]
    _escape_latex_dollars = ctx["_escape_latex_dollars"]
    _render_stock_liquidity_strip = ctx["_render_stock_liquidity_strip"]
    get_cached_fast_quotes = ctx["get_cached_fast_quotes"]
    render_stat_card = ctx["render_stat_card"]
    render_tab_info_guide = ctx["render_tab_info_guide"]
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
        _multi_user_auth = os.environ.get("MERIDIAN_AUTH_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
        with kp1:
            custom_key = st.text_input(
                "Gemini API Key (`GEMINI_API_KEY`)",
                value="" if _multi_user_auth else st.session_state.get("gemini_custom_key", ""),
                type="password",
                help="Powers Financial Copilot Agent (`agents/antigravity_agent.py`) & backup synthesis.",
                key="ui_gemini_key_input",
            )
            in_nvidia_pool = st.text_input(
                "Extra NVIDIA NIM Key Pool (`NVIDIA_API_KEYS`, comma-separated)",
                value="" if _multi_user_auth else os.environ.get("NVIDIA_API_KEYS", os.environ.get("NVIDIA_API_KEY", "")),
                type="password",
                help="Comma-separated `nvapi-...` keys rotated automatically on HTTP 429 rate limits for extra token capacity.",
                key="ui_nvidia_pool_input",
            )
            in_vg_key = st.text_input(
                "Vercel AI Gateway Key (`AI_GATEWAY_API_KEY`)",
                value="" if _multi_user_auth else os.environ.get("AI_GATEWAY_API_KEY", ""),
                type="password",
                help="Powers Vercel AI Gateway free ($0) models via https://ai-gateway.vercel.sh/v1.",
                key="ui_vg_key_input",
            )
        with kp2:
            in_fred_key = st.text_input(
                "FRED Macro API Key (`FRED_API_KEY`, optional)",
                value="" if _multi_user_auth else os.environ.get("FRED_API_KEY", ""),
                type="password",
                key="ui_fred_key_input",
            )
            in_finnhub_key = st.text_input(
                "Finnhub Backup Quote Key (`FINNHUB_API_KEY`, optional)",
                value="" if _multi_user_auth else os.environ.get("FINNHUB_API_KEY", ""),
                type="password",
                key="ui_finnhub_key_input",
            )
            in_dr_url = st.text_input(
                "NVIDIA Deep Researcher URL (`DEEP_RESEARCHER_SERVER_URL`, optional)",
                value="" if _multi_user_auth else os.environ.get("DEEP_RESEARCHER_SERVER_URL", dr_probe_client.base_url),
                help="Local Deep Researcher API (default http://127.0.0.1:8000 via scripts/start_as_skill.ps1).",
                key="ui_dr_url_input",
            )

        dr_badge = "🟢 Online (Tavily Free)" if dr_online else "⚪ Offline"
        fd_badge = "🟢 Connected" if dr_fd_connected else "⚪ Optional Paid MCP (Skipped in $0 Free Mode)"
        drc1, drc2 = st.columns([2, 1])
        drc1.caption(f"🔬 **Deep Researcher (`{dr_probe_client.base_url}`):** {dr_badge} | **Financial Datasets:** {fd_badge}")
        with drc2:
            if dr_online and not dr_fd_connected:
                if st.button("🔗 Connect Paid MCP (Optional)", key="btn_dr_connect_fd", width="stretch"):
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
            st.link_button("🔑 Open Financial Datasets Sign-In", st.session_state["dr_fd_auth_url"], width="content")

        if not _multi_user_auth:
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
        else:
            st.caption("🔒 Multi-user auth is enabled: manage your private encrypted API keys in the **🔑 My API Keys** sidebar panel.")

        if (not _multi_user_auth) and st.button("💾 Save Keys Locally (.streamlit/secrets.toml + .env)", key="btn_save_local_secrets"):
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
        if col_q1.button("🔍 Snapshot: NVDA Valuation", width="stretch"):
            st.session_state["copilot_query_text"] = "Give me a full financial snapshot, P/E ratio, and 1-month volatility for NVDA."
            st.session_state["copilot_trigger_run"] = True
            st.rerun()
        if col_q2.button("⚖️ Compare: GOOGL vs MSFT", width="stretch"):
            st.session_state["copilot_query_text"] = "Compare revenue growth, gross margins, and debt-to-equity between GOOGL and MSFT."
            st.session_state["copilot_trigger_run"] = True
            st.rerun()
        if col_q3.button("🧠 AI Construct: $100k Markowitz", width="stretch"):
            st.session_state["copilot_query_text"] = "Construct an optimal $100,000 Markowitz portfolio across AAPL, MSFT, NVDA, GOOGL, SPY, and TLT with AI conviction views and RiskSentry audit."
            st.session_state["copilot_trigger_run"] = True
            st.rerun()

        wl = st.session_state.get("watchlist", [])
        if wl:
            st.caption("⭐ Query Your Wishlist Companies:")
            wl_c_cols = st.columns(min(len(wl[:6]), 6))
            for i, sym in enumerate(wl[:6]):
                with wl_c_cols[i]:
                    if st.button(f"🔎 {sym}", key=f"copilot_wl_btn_{sym}", width="stretch"):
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
            submit_btn = st.form_submit_button("🚀 Submit Query", type="primary", width="stretch")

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
                pos_submit = st.button("➕ Execute Paper Buy", key="btn_copilot_paper_buy", type="primary", width="stretch")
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
                st.dataframe(pd.DataFrame(holdings_rows), width="stretch", hide_index=True)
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
                    st.dataframe(pd.DataFrame(al_res["allocations"]), width="stretch")

    with ag_tab5:
        st.subheader("📚 Awesome Quant Library Catalog (`wilsonfreitas/awesome-quant`)")
        st.caption("Searchable index of open-source quantitative pricing, backtesting, factor modeling, calendar, and data libraries.")
        from tools.awesome_quant_catalog import search_awesome_quant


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
                    width="stretch",
                    hide_index=True,
                    column_config={"Link": st.column_config.LinkColumn("URL", display_text="Open")},
                )

    with ag_tab6:
        st.subheader("📊 ChartQA Multimodal Vision Lab (`HuggingFaceM4/ChartQA`)")
        st.caption("Browse local ChartQA charts and benchmark Gemini 3.8 Flash ($0), Kimi K3.1 Pro, MiniMax M3.1 Flash, or Nemotron 3.5 Parse.")
        from tools.chartqa_connector import (
            VISION_PROVIDERS,
            load_chartqa_example,
            run_chartqa_inference,
            search_chartqa_queries,
        )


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
                            st.image(cqa_ex["image_bytes"], caption=f"ChartQA `{cqa_split}` #{cqa_idx} ({cqa_ex['origin']})", width="stretch")
                    with cr:
                        st.markdown(f"**Question:** {cqa_ex['query']}")
                        st.caption(f"**Ground Truth Label(s):** `{', '.join(cqa_ex['labels'])}` | **Source:** `{cqa_ex['origin']}`")
                        cqa_custom_q = st.text_input("Custom Prompt Override (optional)", value="", key="cqa_custom_q")
                        if st.button("🤖 Analyze & Score Chart", key="btn_run_chartqa", type="primary", width="stretch"):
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
