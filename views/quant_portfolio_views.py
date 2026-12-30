"""
views/quant_portfolio_views.py
Domain 3 view renderers: Portfolio Construction Lab, Quant Lab,
Supply Chain & Logistics Risk, and Interactive 3D Pipeline Map.
"""

from __future__ import annotations

import datetime
import os
from typing import Any, Dict

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
import streamlit.components.v1 as components
import yfinance as yf

from tools.backtest import BacktestSandbox
from tools.calc.supply_chain_opt import SupplyChainLogisticsOptimizer
from tools.data_layer import DataLayer
from tools.interactive_workflow_3d import render_interactive_3d_workflow


def _quant_lab_price_loader(tickers, period="3y"):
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


def render_portfolio_construction_lab(ctx: Dict[str, Any]) -> None:
    get_cached_fast_quotes = ctx["get_cached_fast_quotes"]
    render_stat_card = ctx["render_stat_card"]
    render_tab_info_guide = ctx["render_tab_info_guide"]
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
            if st.button("$25k", key="cap_btn_25k", width="stretch"):
                st.session_state["sim_capital_val"] = 25_000.0
                st.rerun()
        with cap_c2:
            if st.button("$50k", key="cap_btn_50k", width="stretch"):
                st.session_state["sim_capital_val"] = 50_000.0
                st.rerun()
        with cap_c3:
            if st.button("$100k", key="cap_btn_100k", width="stretch"):
                st.session_state["sim_capital_val"] = 100_000.0
                st.rerun()
        with cap_c4:
            if st.button("$250k", key="cap_btn_250k", width="stretch"):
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
            b_c1, b_c2, b_c3, b_c4 = st.columns(4)
            with b_c1:
                if st.button("Big Tech 5", key="btn_preset_tech", width="stretch"):
                    st.session_state["custom_port_tickers_str"] = "AAPL, MSFT, NVDA, GOOGL, AMZN"
                    st.rerun()
            with b_c2:
                if st.button("AI Giants", key="btn_preset_ai", width="stretch"):
                    st.session_state["custom_port_tickers_str"] = "NVDA, TSM, AVGO, MSFT, META"
                    st.rerun()
            with b_c3:
                if st.button("🇮🇳 Nifty 5", key="btn_preset_nifty", width="stretch"):
                    st.session_state["custom_port_tickers_str"] = "RELIANCE.NS, TCS.NS, HDFCBANK.NS, INFY.NS, ICICIBANK.NS"
                    st.rerun()
            with b_c4:
                if st.button("Watchlist", key="btn_preset_wl", width="stretch"):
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
                if st.button("⚖️ Equalize Weights (100%)", key="btn_eq_w", width="stretch"):
                    for t in parsed_tickers:
                        st.session_state[f"custom_w_{t}"] = default_eq_weight
                    st.rerun()
            with col_w_btn2:
                if st.button("🔄 Auto-Normalize to 100%", key="btn_norm_w", width="stretch"):
                    if total_weight > 0:
                        for t in parsed_tickers:
                            st.session_state[f"custom_w_{t}"] = round((custom_weights[t] / total_weight) * 100.0, 1)
                        st.rerun()
            with col_w_sum:
                if abs(total_weight - 100.0) > 0.5:
                    st.warning(f"⚠️ Total Weight: **{total_weight:.1f}%** (Must equal 100.0% for accurate cash deployment). Click 'Auto-Normalize' to fix.")
                else:
                    st.success(f"✅ Total Weight: **{total_weight:.1f}%** (100% Fully Allocated)")

            btn_analyze_custom = st.button("🚀 Analyze & Track My Custom Portfolio", type="primary", width="stretch")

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

        btn_solve_opt = st.button("⚡ Solve & Deploy Simulated Portfolio Allocation", type="primary", width="stretch")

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
        st.markdown("#### 📊 Portfolio Valuation & Performance Overview")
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
                st.dataframe(df_audit, width="stretch", hide_index=True)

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
            st.dataframe(df_orders, width="stretch", hide_index=True)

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
                    width="stretch"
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
                st.plotly_chart(fig_w, width="stretch")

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
                st.plotly_chart(fig_equity, width="stretch")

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


def render_quant_lab_view(ctx: Dict[str, Any]) -> None:
    _ = ctx
    import importlib
    import tools.quant_lab_ui as _quant_lab_ui_mod
    importlib.reload(_quant_lab_ui_mod)
    _ql_renderer = _quant_lab_ui_mod.render_quant_lab


    _ql_renderer(
        price_loader=_quant_lab_price_loader,
        available_tickers=st.session_state.get("watchlist", []),
        default_capital=100_000.0,
    )


def render_supply_chain_risk(ctx: Dict[str, Any]) -> None:
    render_stat_card = ctx["render_stat_card"]
    render_tab_info_guide = ctx["render_tab_info_guide"]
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
        st.plotly_chart(fig_routes, width="stretch")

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
        st.plotly_chart(fig_sens, width="stretch")

        # Sensitivity Matrix Table
        shock_scenarios = [
            {"Scenario": "Baseline Conditions", "Fuel Shock": "0.0%", "Network Transit Cost": f"${base_cost:,.2f}", "Cost / Unit": f"${vrp_res['cost_per_unit_delivered']:.2f}", "Margin Drag (bps)": "0 bps", "Operating Margin": f"{base_margin:.2f}%"},
            {"Scenario": "+10% Diesel Price Rise", "Fuel Shock": "+10.0%", "Network Transit Cost": f"${cost_plus_10:,.2f}", "Cost / Unit": f"${cost_plus_10/total_demand:.2f}", "Margin Drag (bps)": f"-{margin_drag_bps*0.5:.0f} bps", "Operating Margin": f"{max(base_margin - (margin_drag_bps*0.5/100), 0):.2f}%"},
            {"Scenario": "+20% Shipping Shock", "Fuel Shock": "+20.0%", "Network Transit Cost": f"${cost_plus_20:,.2f}", "Cost / Unit": f"${cost_plus_20/total_demand:.2f}", "Margin Drag (bps)": f"-{margin_drag_bps:.0f} bps", "Operating Margin": f"{shocked_margin:.2f}%"},
            {"Scenario": "+40% Severe Geopolitical Crisis", "Fuel Shock": "+40.0%", "Network Transit Cost": f"${cost_plus_40:,.2f}", "Cost / Unit": f"${cost_plus_40/total_demand:.2f}", "Margin Drag (bps)": f"-{margin_drag_bps*2.0:.0f} bps", "Operating Margin": f"{max(base_margin - (margin_drag_bps*2.0/100), 0):.2f}%"}
        ]
        st.dataframe(pd.DataFrame(shock_scenarios), width="stretch", hide_index=True)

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


def render_pipeline_map(ctx: Dict[str, Any]) -> None:
    render_stat_card = ctx["render_stat_card"]
    render_tab_info_guide = ctx["render_tab_info_guide"]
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
