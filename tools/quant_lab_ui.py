"""
Modular Streamlit UI for the Quant Lab tab.
Keeps dashboard.py thin: import and call `render_quant_lab()` inside your tab.
"""

from __future__ import annotations

from typing import Callable, Dict, List, Optional

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from tools.calc.ma_crossover import run_ma_crossover_backtest
from tools.calc.markowitz_opt import run_markowitz_optimization
from tools.quant_ai_builder import (
    SUGGESTED_BASKETS,
    SUGGESTED_MA_TICKERS,
    ai_construct_portfolio,
    format_company_option,
    generate_ai_conviction_views,
    get_company_universe,
    parse_company_option,
)


@st.cache_data(ttl=900, show_spinner=False)
def _default_fetch_prices(tickers: List[str], period: str = "3y") -> pd.DataFrame:
    """
    Fallback OHLCV loader using yfinance if `tools.data_layer` is not injected.
    """
    import yfinance as yf

    raw = yf.download(tickers, period=period, auto_adjust=True, progress=False)
    if isinstance(raw.columns, pd.MultiIndex):
        closes = raw["Close"]
    else:
        closes = raw[["Close"]].rename(columns={"Close": tickers[0]})
    return closes.dropna(how="any")


def _build_metrics_comparison_df(bt) -> pd.DataFrame:
    sm, bm = bt.strategy_metrics, bt.benchmark_metrics
    rows = [
        ("Total Return", f"{sm.total_return:.2%}", f"{bm.total_return:.2%}"),
        ("CAGR", f"{sm.cagr:.2%}", f"{bm.cagr:.2%}"),
        ("Annualized Volatility", f"{sm.annualized_volatility:.2%}", f"{bm.annualized_volatility:.2%}"),
        ("Sharpe Ratio", f"{sm.sharpe_ratio:.2f}", f"{bm.sharpe_ratio:.2f}"),
        ("Sortino Ratio", f"{sm.sortino_ratio:.2f}", f"{bm.sortino_ratio:.2f}"),
        ("Max Drawdown", f"{sm.max_drawdown:.2%}", f"{bm.max_drawdown:.2%}"),
        ("Calmar Ratio", f"{sm.calmar_ratio:.2f}", f"{bm.calmar_ratio:.2f}"),
        ("Win Rate", f"{sm.win_rate:.1%}", f"{bm.win_rate:.1%}"),
        ("Profit Factor", f"{sm.profit_factor:.2f}", f"{bm.profit_factor:.2f}"),
        ("Total Closed Trades", f"{sm.total_trades}", f"{bm.total_trades}"),
        ("Market Exposure", f"{sm.time_in_market:.1%}", f"{bm.time_in_market:.1%}"),
    ]
    return pd.DataFrame(rows, columns=["Metric", "MA Crossover Strategy", "Buy & Hold Benchmark"])


def render_quant_lab(
    price_loader: Optional[Callable[[List[str], str], pd.DataFrame]] = None,
    available_tickers: Optional[List[str]] = None,
    default_capital: float = 100000.0,
) -> None:
    loader = price_loader or _default_fetch_prices
    st.header("Quant Lab — Portfolio Optimization, AI Construction & Systematic Backtesting")

    universe_tickers = get_company_universe(available_tickers)
    company_options = [format_company_option(t) for t in universe_tickers]

    tab_mk, tab_ma = st.tabs([
        "Markowitz Efficient Frontier & AI Builder",
        "50/200 MA Crossover Backtest",
    ])

    # =========================================================================
    # TAB 1: MARKOWITZ EFFICIENT FRONTIER & AI BUILDER
    # =========================================================================
    with tab_mk:
        st.markdown("##### Suggested Sample Baskets (Click to Load or Run Sample)")
        preset_names = list(SUGGESTED_BASKETS.keys())
        if available_tickers and len(available_tickers) >= 2:
            preset_names = ["My Watchlist"] + preset_names

        preset_cols = st.columns(len(preset_names) + 1)
        if "mk_selected_options" not in st.session_state:
            st.session_state["mk_selected_options"] = [
                format_company_option(t) for t in ("AAPL", "MSFT", "NVDA", "GOOGL", "SPY", "TLT")
            ]

        auto_run_sample = False
        for idx, pname in enumerate(preset_names):
            with preset_cols[idx]:
                if st.button(pname, key=f"mk_preset_{idx}", use_container_width=True):
                    if pname == "My Watchlist":
                        chosen = [str(t).strip().upper() for t in (available_tickers or []) if str(t).strip()][:8]
                    else:
                        chosen = SUGGESTED_BASKETS[pname]["tickers"]
                    st.session_state["mk_selected_options"] = [format_company_option(t) for t in chosen]
                    auto_run_sample = True

        with preset_cols[-1]:
            run_sample_btn = st.button("Run Sample Portfolio", key="mk_run_sample", use_container_width=True)
            if run_sample_btn:
                auto_run_sample = True

        sel_col, custom_col = st.columns([2.4, 1.2])
        selected_options = sel_col.multiselect(
            "Select Companies",
            options=list(dict.fromkeys(company_options + st.session_state["mk_selected_options"])),
            default=st.session_state["mk_selected_options"],
            key="mk_company_multiselect",
            help="Pick 2 or more companies/ETFs from the universe or your Watchlist.",
        )
        st.session_state["mk_selected_options"] = selected_options

        custom_tickers_raw = custom_col.text_input(
            "Add Custom Tickers (comma-separated)",
            value="",
            placeholder="e.g. COST, BTC-USD, RELIANCE.NS",
            key="mk_custom_tickers",
        )

        c1, c2, c3, c4 = st.columns(4)
        period = c1.selectbox("Lookback", ["1y", "2y", "3y", "5y"], index=2, key="mk_period")
        rf_pct = c2.number_input("Risk-Free Rate (%)", value=4.0, step=0.25, key="mk_rf")
        cov_method = c3.selectbox(
            "Covariance Estimator",
            ["ledoit_wolf", "sample"],
            index=0,
            key="mk_cov",
        )
        total_capital = c4.number_input(
            "Target Capital ($)",
            min_value=1000.0,
            value=float(default_capital),
            step=10000.0,
            key="mk_capital",
        )

        c5, c6, c7, c8 = st.columns(4)
        n_sims = c5.slider("Monte Carlo Portfolios", 1000, 25000, 10000, step=1000, key="mk_sims")
        min_w = c6.slider("Min Asset Weight", 0.0, 0.2, 0.0, step=0.02, key="mk_minw")
        max_w = c7.slider("Max Single-Asset Weight", 0.2, 1.0, 0.4, step=0.05, key="mk_maxw")
        frontier_pts = c8.slider("Frontier Points", 15, 100, 50, step=5, key="mk_frontier_pts")

        with st.expander("AI Agent Conviction Views (Black-Litterman Blending)", expanded=False):
            v1, v2 = st.columns([1.2, 2.0])
            use_ai_views = v1.checkbox(
                "Enable AI Conviction Views",
                value=True,
                key="mk_use_ai_views",
                help="Blends quantitative drift + 50/200 MA regime signals into expected returns.",
            )
            view_confidence = v2.slider(
                "AI View Confidence",
                0.0,
                1.0,
                0.35,
                step=0.05,
                key="mk_view_conf",
                disabled=not use_ai_views,
            )

        btn_col1, btn_col2 = st.columns(2)
        run_mk = btn_col1.button("Run Markowitz Optimization", type="primary", use_container_width=True)
        run_ai_construct = btn_col2.button(
            "AI Auto-Construct & Risk-Audit Portfolio",
            use_container_width=True,
            help="Automatically generates AI/MA-regime views, optimizes Markowitz weights, and audits via RiskSentry.",
        )

        merged_tickers = [parse_company_option(o) for o in selected_options]
        for raw_t in custom_tickers_raw.split(","):
            sym = raw_t.strip().upper()
            if sym and sym not in merged_tickers:
                merged_tickers.append(sym)

        if run_mk or run_ai_construct or auto_run_sample:
            if len(merged_tickers) < 2:
                st.error("Please select or enter at least 2 companies/tickers.")
            else:
                with st.spinner("Computing covariance matrix, AI views, efficient frontier, and Monte Carlo cloud..."):
                    try:
                        if run_ai_construct or use_ai_views:
                            ai_bundle = ai_construct_portfolio(
                                tickers=merged_tickers,
                                period=period,
                                total_capital=float(total_capital),
                                risk_free_rate=rf_pct / 100.0,
                                min_weight=float(min_w),
                                max_weight=float(max_w),
                                cov_method=cov_method,
                                view_confidence=float(view_confidence),
                                n_simulations=int(n_sims),
                                use_ai_views=bool(use_ai_views or run_ai_construct),
                                apply_to_paper_portfolio=False,
                                price_loader=loader,
                            )
                            st.session_state["mk_last_bundle"] = ai_bundle
                            st.session_state["mk_last_res"] = ai_bundle["markowitz_result"]
                        else:
                            prices = loader(merged_tickers, period)
                            res = run_markowitz_optimization(
                                prices=prices,
                                risk_free_rate=rf_pct / 100.0,
                                n_simulations=int(n_sims),
                                min_weight=float(min_w),
                                max_weight=float(max_w),
                                cov_method=cov_method,
                                frontier_points=int(frontier_pts),
                            )
                            st.session_state["mk_last_res"] = res
                            st.session_state["mk_last_bundle"] = None
                    except Exception as exc:
                        st.error(f"Optimization failed: {exc}")

        if st.session_state.get("mk_last_res") is not None:
            res = st.session_state["mk_last_res"]
            bundle = st.session_state.get("mk_last_bundle")

            # KPI Metrics
            k1, k2, k3, k4, k5 = st.columns(5)
            k1.metric("Max Sharpe Return", f"{res.max_sharpe_portfolio.expected_return:.2%}")
            k2.metric("Max Sharpe Volatility", f"{res.max_sharpe_portfolio.volatility:.2%}")
            k3.metric("Max Sharpe Ratio", f"{res.max_sharpe_portfolio.sharpe_ratio:.2f}")
            k4.metric("Min Vol Volatility", f"{res.min_vol_portfolio.volatility:.2%}")
            shrink_txt = f"{res.shrinkage_intensity:.3f}" if res.shrinkage_intensity is not None else "0.000 (Sample)"
            k5.metric("LW Shrinkage (delta)", shrink_txt)

            if bundle and bundle.get("risk_sentry_audit"):
                audit = bundle["risk_sentry_audit"]
                status = audit.get("overall_status", "CHECKED")
                st.info(f"PortfolioRiskSentry Audit: **{status}** | Tickers: {', '.join(res.tickers)}")

            # Efficient Frontier + Monte Carlo Cloud
            fig = go.Figure()
            fig.add_trace(
                go.Scattergl(
                    x=res.simulations["volatility"] * 100,
                    y=res.simulations["return"] * 100,
                    mode="markers",
                    marker=dict(
                        size=4,
                        color=res.simulations["sharpe"],
                        colorscale="Viridis",
                        showscale=True,
                        colorbar=dict(title="Sharpe"),
                        opacity=0.65,
                    ),
                    name="Simulated Portfolios",
                )
            )
            fig.add_trace(
                go.Scatter(
                    x=res.efficient_frontier["volatility"] * 100,
                    y=res.efficient_frontier["return"] * 100,
                    mode="lines",
                    line=dict(color="#ffffff", width=3),
                    name="Analytical Efficient Frontier",
                )
            )
            fig.add_trace(
                go.Scatter(
                    x=[res.max_sharpe_portfolio.volatility * 100],
                    y=[res.max_sharpe_portfolio.expected_return * 100],
                    mode="markers",
                    marker=dict(symbol="star", size=16, color="#00e676", line=dict(width=1, color="black")),
                    name="Max Sharpe Portfolio",
                )
            )
            fig.add_trace(
                go.Scatter(
                    x=[res.min_vol_portfolio.volatility * 100],
                    y=[res.min_vol_portfolio.expected_return * 100],
                    mode="markers",
                    marker=dict(symbol="diamond", size=14, color="#ff9100", line=dict(width=1, color="black")),
                    name="Min Volatility Portfolio",
                )
            )
            fig.update_layout(
                title="Markowitz Efficient Frontier (Annualized)",
                xaxis_title="Annualized Volatility (%)",
                yaxis_title="Annualized Expected Return (%)",
                template="plotly_dark",
                height=500,
            )
            st.plotly_chart(fig, use_container_width=True)

            # Allocations & Correlation
            w_col, corr_col = st.columns(2)
            with w_col:
                st.subheader("Optimal Portfolio Allocations")
                if bundle and bundle.get("allocations"):
                    alloc_df = pd.DataFrame(bundle["allocations"])[
                        ["ticker", "company", "weight_pct", "allocated_usd", "target_shares", "ai_view_pct", "rationale"]
                    ]
                    alloc_df.columns = ["Ticker", "Company", "Max Sharpe (%)", "Target ($)", "Est. Shares", "AI View (%)", "AI / MA Signal"]
                    st.dataframe(alloc_df, use_container_width=True)
                else:
                    weights_df = pd.DataFrame(
                        {
                            "Max Sharpe (%)": {k: v * 100 for k, v in res.max_sharpe_portfolio.weights.items()},
                            "Min Volatility (%)": {k: v * 100 for k, v in res.min_vol_portfolio.weights.items()},
                            "Target ($)": {k: v * float(total_capital) for k, v in res.max_sharpe_portfolio.weights.items()},
                        }
                    ).round(2)
                    st.dataframe(weights_df, use_container_width=True)

                if st.button("Construct & Deploy Max Sharpe Portfolio to Paper Book", key="mk_deploy_paper", use_container_width=True):
                    try:
                        deploy_res = ai_construct_portfolio(
                            tickers=res.tickers,
                            period=period,
                            total_capital=float(total_capital),
                            risk_free_rate=rf_pct / 100.0,
                            min_weight=float(min_w),
                            max_weight=float(max_w),
                            cov_method=cov_method,
                            view_confidence=float(view_confidence),
                            n_simulations=int(n_sims),
                            use_ai_views=bool(use_ai_views),
                            apply_to_paper_portfolio=True,
                            price_loader=loader,
                        )
                        orders_n = (deploy_res.get("execution_summary") or {}).get("orders_submitted", 0)
                        st.success(f"Constructed portfolio and submitted {orders_n} orders to Paper Trading Book.")
                    except Exception as exc:
                        st.error(f"Paper portfolio deployment failed: {exc}")

            with corr_col:
                st.subheader("Asset Correlation Matrix")
                corr_fig = go.Figure(
                    data=go.Heatmap(
                        z=res.correlation_matrix.values,
                        x=res.correlation_matrix.columns,
                        y=res.correlation_matrix.index,
                        zmin=-1,
                        zmax=1,
                        colorscale="RdBu",
                        text=res.correlation_matrix.round(2).values,
                        texttemplate="%{text}",
                    )
                )
                corr_fig.update_layout(template="plotly_dark", height=360, margin=dict(l=10, r=10, t=10, b=10))
                st.plotly_chart(corr_fig, use_container_width=True)

            with st.expander("Full Model Diagnostics: Annualized Covariance Matrix & Efficient Frontier"):
                d_col1, d_col2 = st.columns(2)
                with d_col1:
                    st.caption("Annualized Covariance Matrix")
                    st.dataframe(res.covariance_matrix.round(5), use_container_width=True)
                with d_col2:
                    st.caption("Analytical Efficient Frontier Points")
                    ef_disp = res.efficient_frontier.copy()
                    ef_disp["return"] = (ef_disp["return"] * 100).round(2)
                    ef_disp["volatility"] = (ef_disp["volatility"] * 100).round(2)
                    ef_disp["sharpe"] = ef_disp["sharpe"].round(3)
                    ef_disp.columns = ["Return (%)", "Volatility (%)", "Sharpe"]
                    st.dataframe(ef_disp, use_container_width=True)

    # =========================================================================
    # TAB 2: 50/200 MA CROSSOVER BACKTEST
    # =========================================================================
    with tab_ma:
        st.markdown("##### Suggested Sample Tickers (Click to Backtest)")
        ma_sample_cols = st.columns(len(SUGGESTED_MA_TICKERS))
        if "ma_selected_option" not in st.session_state:
            st.session_state["ma_selected_option"] = format_company_option("SPY")

        auto_run_ma_sample = False
        for i, sym in enumerate(SUGGESTED_MA_TICKERS):
            with ma_sample_cols[i]:
                if st.button(sym, key=f"ma_sample_{sym}", use_container_width=True):
                    st.session_state["ma_selected_option"] = format_company_option(sym)
                    auto_run_ma_sample = True

        b1, b1b, b2, b3, b4 = st.columns([1.8, 1.0, 0.9, 0.9, 0.9])
        ma_sel_opts = list(dict.fromkeys([st.session_state["ma_selected_option"]] + company_options))
        selected_ma_opt = b1.selectbox(
            "Select Company",
            options=ma_sel_opts,
            index=0,
            key="ma_company_select",
        )
        st.session_state["ma_selected_option"] = selected_ma_opt
        custom_ma_ticker = b1b.text_input("Or Custom Ticker", "", placeholder="e.g. AMD", key="ma_custom_ticker").strip().upper()
        ticker = custom_ma_ticker or parse_company_option(selected_ma_opt)

        ma_period = b2.selectbox("Lookback", ["2y", "3y", "5y", "10y"], index=2, key="ma_period")
        fast_w = b3.number_input("Fast SMA", min_value=5, max_value=150, value=50, step=5, key="ma_fast")
        slow_w = b4.number_input("Slow SMA", min_value=20, max_value=400, value=200, step=10, key="ma_slow")

        b5, b6, b7, b8, b9 = st.columns([1.1, 0.9, 0.9, 0.9, 1.2])
        init_cap = b5.number_input("Initial Capital ($)", value=float(default_capital), step=10000.0, key="ma_cap")
        slip_bps = b6.number_input("Slippage (bps)", value=5.0, step=1.0, key="ma_slip")
        comm_bps = b7.number_input("Commission (bps)", value=1.0, step=0.5, key="ma_comm")
        ma_rf_pct = b8.number_input("Risk-Free (%)", value=4.0, step=0.25, key="ma_rf")
        cash_earns_rf = b9.checkbox("Cash Earns Risk-Free Rate", value=False, key="ma_cash_rf")

        run_ma = st.button("Run MA Backtest", type="primary", use_container_width=True)

        if run_ma or auto_run_ma_sample:
            with st.spinner(f"Backtesting {fast_w}/{slow_w} SMA crossover on {ticker}..."):
                try:
                    prices = loader([ticker], ma_period)
                    bt = run_ma_crossover_backtest(
                        prices=prices[ticker],
                        ticker=ticker,
                        fast_window=int(fast_w),
                        slow_window=int(slow_w),
                        initial_capital=float(init_cap),
                        slippage_bps=float(slip_bps),
                        commission_bps=float(comm_bps),
                        risk_free_rate=float(ma_rf_pct) / 100.0,
                        cash_earns_rf=bool(cash_earns_rf),
                    )
                    st.session_state["ma_last_bt"] = bt
                    st.session_state["ma_last_ticker"] = ticker
                except Exception as exc:
                    st.error(f"Backtest failed: {exc}")

        if st.session_state.get("ma_last_bt") is not None:
            bt = st.session_state["ma_last_bt"]
            bt_ticker = st.session_state.get("ma_last_ticker", bt.ticker)
            sm, bm = bt.strategy_metrics, bt.benchmark_metrics

            m1, m2, m3, m4, m5 = st.columns(5)
            m1.metric("Strategy Return", f"{sm.total_return:.2%}", f"{sm.total_return - bm.total_return:+.2%} vs B&H")
            m2.metric("CAGR", f"{sm.cagr:.2%}", f"{sm.cagr - bm.cagr:+.2%} vs B&H")
            m3.metric("Volatility", f"{sm.annualized_volatility:.2%}", f"{sm.annualized_volatility - bm.annualized_volatility:+.2%}", delta_color="inverse")
            m4.metric("Sharpe Ratio", f"{sm.sharpe_ratio:.2f}", f"{sm.sharpe_ratio - bm.sharpe_ratio:+.2f}")
            m5.metric("Max Drawdown", f"{sm.max_drawdown:.2%}", f"{sm.max_drawdown - bm.max_drawdown:+.2%}")

            ts = bt.timeseries

            # 1. Price + SMAs + Signals
            price_fig = go.Figure()
            price_fig.add_trace(go.Scatter(x=ts.index, y=ts["close"], name=f"{bt_ticker} Close", line=dict(color="#90caf9", width=1.5)))
            price_fig.add_trace(go.Scatter(x=ts.index, y=ts["sma_fast"], name=f"SMA {bt.fast_window}", line=dict(color="#00e676", width=1.5)))
            price_fig.add_trace(go.Scatter(x=ts.index, y=ts["sma_slow"], name=f"SMA {bt.slow_window}", line=dict(color="#ff5252", width=1.8)))

            buys = ts[ts["event"] == "BUY"]
            sells = ts[ts["event"] == "SELL"]
            price_fig.add_trace(go.Scatter(x=buys.index, y=buys["close"], mode="markers", name="Golden Cross (Buy)", marker=dict(symbol="triangle-up", size=11, color="#00e676")))
            price_fig.add_trace(go.Scatter(x=sells.index, y=sells["close"], mode="markers", name="Death Cross (Sell)", marker=dict(symbol="triangle-down", size=11, color="#ff5252")))
            price_fig.update_layout(title=f"{bt_ticker} Price & {bt.fast_window}/{bt.slow_window} Moving Averages", template="plotly_dark", height=400)
            st.plotly_chart(price_fig, use_container_width=True)

            # 2. Equity Curve
            eq_fig = go.Figure()
            eq_fig.add_trace(go.Scatter(x=ts.index, y=ts["strategy_equity"], name="MA Crossover Strategy", line=dict(color="#00e676", width=2.2)))
            eq_fig.add_trace(go.Scatter(x=ts.index, y=ts["bh_equity"], name="Buy & Hold Benchmark", line=dict(color="#b0bec5", width=1.8, dash="dot")))
            eq_fig.update_layout(title="Equity Curve Comparison ($)", yaxis_title="Portfolio Value ($)", template="plotly_dark", height=360)
            st.plotly_chart(eq_fig, use_container_width=True)

            # 3. Underwater Drawdown
            dd_fig = go.Figure()
            dd_fig.add_trace(go.Scatter(x=ts.index, y=ts["strategy_dd"] * 100, name="Strategy Drawdown (%)", fill="tozeroy", line=dict(color="#ff9100")))
            dd_fig.add_trace(go.Scatter(x=ts.index, y=ts["bh_dd"] * 100, name="Buy & Hold Drawdown (%)", line=dict(color="#ef5350", dash="dot")))
            dd_fig.update_layout(title="Underwater Drawdown (%)", yaxis_title="Drawdown (%)", template="plotly_dark", height=300)
            st.plotly_chart(dd_fig, use_container_width=True)

            st.subheader("Full Strategy vs Buy & Hold Performance Metrics")
            st.dataframe(_build_metrics_comparison_df(bt), use_container_width=True)

            with st.expander(f"Trade Log ({sm.total_trades} trades | Win Rate: {sm.win_rate:.1%} | Profit Factor: {sm.profit_factor:.2f})"):
                if not bt.trades.empty:
                    st.dataframe(bt.trades, use_container_width=True)
                else:
                    st.info("No trades triggered in this window.")
