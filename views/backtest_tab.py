"""
views/backtest_tab.py - Interactive Signal Backtesting & Alpha Attribution Tab
Evaluates persisted Live & Demo signals from `signal_ledger` against forward 7-day
and 30-day stock returns & benchmark alpha with Plotly attribution charts, Cohort Curve,
Audit Ledger, and CSV / fpdf2 PDF Summary downloads.
"""

from __future__ import annotations

from typing import Callable, Optional

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from analytics.backtest_engine import REGIME_ORDER, run_signal_backtest
from data.signal_ledger import clear_demo_signals, load_signals, seed_demo_signals
from reports.backtest_memo import build_backtest_csv, build_backtest_pdf


_REGIME_COLORS = {
    "Smart-Money Accumulation": "#10B981",
    "Aligned Bullish": "#38BDF8",
    "Neutral / Mixed": "#F59E0B",
    "Aligned Bearish": "#FB7185",
    "Crowded Retail Euphoria": "#EF4444",
}


def render_backtesting_tab(render_tab_info_guide: Optional[Callable] = None) -> None:
    """Render the dedicated Backtesting & Alpha Attribution view."""
    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">Signal Backtesting & Alpha Attribution</div>', unsafe_allow_html=True)
        st.markdown(
            '<div class="meridian-intro">Zero-look-ahead attribution testing historical Conviction Scores and Divergence Regimes against realized 7-day (5 trading days) and 30-day (21 trading days) stock returns & benchmark alpha.</div>',
            unsafe_allow_html=True,
        )
    with col_info:
        if render_tab_info_guide:
            render_tab_info_guide(
                title="Signal Backtesting & Alpha Attribution",
                purpose="Auditing whether Conviction Scores and Smart-Money Divergence signals generate positive out-of-sample alpha over SPY/QQQ/^FTSE.",
                capabilities=[
                    "Zero look-ahead weekend/holiday alignment using searchsorted on daily auto-adjusted Close series",
                    "Pending window protection: signals under 5 or 21 trading days remain marked Pending without extrapolation",
                    "Spearman Rank Information Coefficient (IC) and non-overlapping Smart-Money Cohort Curve vs. Benchmark",
                    "Day-1 Demo Ledger Seeder (25 historical signals across 8 tickers) + full CSV and fpdf2 PDF Summary export",
                ],
                use_case="Validate signal edge across regimes before relying on Conviction rankings in live portfolio sizing.",
                methodology="Auto-adjusted yfinance Close returns aligned on trading date t vs t+5 / t+21; Alpha = Stock Return - Benchmark Return.",
            )

    # 1. Controls Bar & Demo Seeder
    with st.container(border=True):
        c1, c2, c3, c4, c5 = st.columns([1.3, 1.1, 1.2, 1.5, 1.1])
        with c1:
            horizon_choice = st.radio(
                "Forward Horizon",
                ["30-Day (21 Trading Days)", "7-Day (5 Trading Days)"],
                key="bt_horizon_choice",
            )
            horizon_days = 21 if "30-Day" in horizon_choice else 5
        with c2:
            bench_choice = st.selectbox(
                "Benchmark",
                ["SPY", "QQQ", "^FTSE", "Custom"],
                index=0,
                key="bt_bench_select",
            )
            if bench_choice == "Custom":
                bench_ticker = st.text_input("Custom Benchmark", value="SPY", key="bt_bench_custom").strip().upper() or "SPY"
            else:
                bench_ticker = bench_choice
        with c3:
            scope_choice = st.radio(
                "Data Scope",
                ["Include Demo Signals", "Live Signals Only"],
                index=0,
                key="bt_scope_choice",
            )
            include_demo = "Demo" in scope_choice
        with c4:
            regimes_selected = st.multiselect(
                "Divergence Regimes",
                REGIME_ORDER,
                default=REGIME_ORDER,
                key="bt_regimes_filter",
            )
        with c5:
            min_conv = st.slider(
                "Min Conviction",
                min_value=0,
                max_value=90,
                value=0,
                step=5,
                key="bt_min_conv",
            )

        s1, s2, s3 = st.columns([1.5, 1.2, 2.5])
        with s1:
            if st.button("🌱 Load Sample Historical Ledger (Demo)", use_container_width=True, key="bt_seed_demo_btn"):
                with st.spinner("Seeding 25 historical signals (45–90 days ago) across 8 liquid US tickers..."):
                    cnt = seed_demo_signals()
                st.toast(f"Seeded {cnt} historical demo signals.", icon="🌱")
                st.rerun()
        with s2:
            if st.button("🧹 Clear Demo Data", use_container_width=True, key="bt_clear_demo_btn"):
                removed = clear_demo_signals()
                st.toast(f"Removed {removed} demo signals from signal_ledger.", icon="🧹")
                st.rerun()
        with s3:
            all_saved = load_signals(include_demo=True)
            live_cnt = sum(1 for r in all_saved if not r.is_demo)
            demo_cnt = sum(1 for r in all_saved if r.is_demo)
            st.caption(f"Ledger Inventory: **{live_cnt} Live Signals** · **{demo_cnt} Demo Signals** stored in `data/sentiment_cache.db`.")

    # Evaluate Signals
    summary = run_signal_backtest(
        include_demo=include_demo,
        benchmark_ticker=bench_ticker,
        horizon_days=horizon_days,
        regimes_filter=regimes_selected,
        min_conviction=min_conv,
    )

    if summary.demo_signals_count > 0:
        st.warning(
            f"⚠️ Demo Data Active: Attribution currently includes **{summary.demo_signals_count} seeded historical demo signals** (`is_demo=1`) alongside live runs. Switch Data Scope to **Live Signals Only** or click **Clear Demo Data** to audit strictly live runs."
        )

    if summary.total_signals == 0:
        st.info(
            "No matching signals found in `signal_ledger`. Run **Sentiment & Conviction Agent** or **Watchlist Screener** to log live signals, or click **🌱 Load Sample Historical Ledger (Demo)** above to populate 25 historical signals immediately."
        )
        return

    # 2. Top KPI Summary Row
    ic_val = summary.ic_conviction_30d if horizon_days >= 21 else summary.ic_conviction_7d
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Matured / Pending Signals", f"{summary.matured_count} / {summary.pending_count}", f"{summary.total_signals} Total Tracked")
    k2.metric(
        "Smart-Money Accumulation Avg Alpha",
        f"{summary.smart_money_avg_alpha_pct:+.2f}%" if summary.smart_money_avg_alpha_pct is not None else "Pending",
        f"vs. {summary.benchmark_ticker} ({horizon_days}td)",
    )
    k3.metric(
        "High-Conviction (>=70) Beat Bench%",
        f"{summary.high_conviction_beat_rate_pct:.1f}%" if summary.high_conviction_beat_rate_pct is not None else "Pending",
        "Alpha > 0 Hit Rate",
    )
    k4.metric(
        "Conviction Spearman IC",
        f"{ic_val:+.3f}" if ic_val is not None else "N/A (<5 matured)",
        f"Spread IC: {summary.ic_spread_30d if horizon_days >= 21 else summary.ic_spread_7d or 0.0:+.3f}" if ic_val is not None else "Needs >= 5 matured",
        help="Rank correlation between Conviction Score and Forward Benchmark Alpha. > 0.05 indicates useful predictive signal; > 0.10 indicates strong alpha factor.",
    )

    # Export Buttons
    dl1, dl2, dl3 = st.columns([1.2, 1.3, 2.5])
    with dl1:
        st.download_button(
            "📥 Download Backtest CSV",
            data=build_backtest_csv(summary),
            file_name=f"signal_backtest_{summary.benchmark_ticker}_{horizon_days}td.csv",
            mime="text/csv",
            use_container_width=True,
            key="bt_dl_csv",
        )
    with dl2:
        st.download_button(
            "📄 Download Backtest Summary PDF",
            data=build_backtest_pdf(summary),
            file_name=f"signal_backtest_summary_{summary.benchmark_ticker}_{horizon_days}td.pdf",
            mime="application/pdf",
            use_container_width=True,
            key="bt_dl_pdf",
        )
    with dl3:
        st.caption(f"Zero-look-ahead trading day alignment against auto-adjusted `Close` series for **{summary.benchmark_ticker}**.")

    # 3. Three Interactive Plotly Visualizations
    use_30 = horizon_days >= 21
    matured = [
        o
        for o in summary.outcomes
        if (
            (o.status_30d == "Matured" and o.alpha_30d_pct is not None and o.return_30d_pct is not None)
            if use_30
            else (o.status_7d == "Matured" and o.alpha_7d_pct is not None and o.return_7d_pct is not None)
        )
    ]

    ch1, ch2 = st.columns(2)
    with ch1:
        fig_sc = go.Figure()
        if matured:
            y_metric_choice = "alpha"
            for reg in list(dict.fromkeys(r.divergence_regime for r in matured)):
                sub = [r for r in matured if r.divergence_regime == reg]
                y_vals = [float(r.alpha_30d_pct if use_30 else r.alpha_7d_pct) for r in sub]
                ret_vals = [float(r.return_30d_pct if use_30 else r.return_7d_pct) for r in sub]
                fig_sc.add_trace(
                    go.Scatter(
                        x=[r.conviction_score for r in sub],
                        y=y_vals,
                        mode="markers",
                        name=reg,
                        marker=dict(size=10, color=_REGIME_COLORS.get(reg, "#94A3B8"), opacity=0.88, line=dict(width=1, color="#F8FAFC")),
                        customdata=[[r.ticker, r.signal_date, r.divergence_spread, rv] for r, rv in zip(sub, ret_vals)],
                        hovertemplate=(
                            "<b>%{customdata[0]}</b> (%{customdata[1]})<br>"
                            "Conviction: %{x}/100<br>"
                            "Alpha vs Bench: %{y:+.2f}%<br>"
                            "Raw Return: %{customdata[3]:+.2f}%<br>"
                            "Spread: %{customdata[2]:+.1f}<extra></extra>"
                        ),
                    )
                )
            # Linear OLS trendline
            xs = np.array([r.conviction_score for r in matured], dtype=float)
            ys = np.array([float(r.alpha_30d_pct if use_30 else r.alpha_7d_pct) for r in matured], dtype=float)
            if len(xs) >= 2 and len(np.unique(xs)) >= 2:
                slope, intercept = np.polyfit(xs, ys, 1)
                x_line = np.linspace(float(xs.min()), float(xs.max()), 30)
                fig_sc.add_trace(
                    go.Scatter(
                        x=x_line,
                        y=slope * x_line + intercept,
                        mode="lines",
                        name="Linear Fit",
                        line=dict(color="#E2E8F0", width=2, dash="dash"),
                    )
                )
        fig_sc.add_hline(y=0, line_dash="dot", line_color="#64748B")
        fig_sc.update_layout(
            title=f"Conviction Score vs. Forward Alpha ({summary.horizon_label})",
            xaxis_title="Conviction Score (0–100)",
            yaxis_title=f"Alpha vs. {summary.benchmark_ticker} (%)",
            template="plotly_dark",
            height=370,
            margin=dict(l=25, r=20, t=45, b=30),
        )
        st.plotly_chart(fig_sc, use_container_width=True)

    with ch2:
        fig_bar = go.Figure()
        reg_names = [rs.group_name for rs in summary.regime_stats if rs.signal_count > 0]
        a7_bars = [rs.mean_alpha_7d_pct if rs.mean_alpha_7d_pct is not None else 0.0 for rs in summary.regime_stats if rs.signal_count > 0]
        a30_bars = [rs.mean_alpha_30d_pct if rs.mean_alpha_30d_pct is not None else 0.0 for rs in summary.regime_stats if rs.signal_count > 0]
        if reg_names:
            fig_bar.add_trace(go.Bar(name="7d Alpha (%)", x=reg_names, y=a7_bars, marker_color="#38BDF8"))
            fig_bar.add_trace(go.Bar(name="30d Alpha (%)", x=reg_names, y=a30_bars, marker_color="#10B981"))
        fig_bar.add_hline(y=0, line_dash="dash", line_color="#94A3B8")
        fig_bar.update_layout(
            title=f"Mean Alpha vs. {summary.benchmark_ticker} by Divergence Regime",
            barmode="group",
            yaxis_title="Mean Benchmark Alpha (%)",
            template="plotly_dark",
            height=370,
            margin=dict(l=25, r=20, t=45, b=30),
            legend=dict(orientation="h", yanchor="bottom", y=1.02),
        )
        st.plotly_chart(fig_bar, use_container_width=True)

    # Chart 3: Equal-Weight Non-Overlapping Signal Cohort Curve
    fig_cohort = go.Figure()
    if summary.cohort_curve:
        c_df = pd.DataFrame([p.model_dump() for p in summary.cohort_curve])
        x_labels = [f"{r['signal_date']} ({r['ticker']})" for _, r in c_df.iterrows()]
        fig_cohort.add_trace(
            go.Scatter(
                x=x_labels,
                y=c_df["cum_cohort_pct"],
                mode="lines+markers",
                name="Smart-Money + High-Conviction (>=70) Cohort",
                line=dict(color="#10B981", width=3),
            )
        )
        fig_cohort.add_trace(
            go.Scatter(
                x=x_labels,
                y=c_df["cum_benchmark_pct"],
                mode="lines+markers",
                name=f"{summary.benchmark_ticker} Matched Windows",
                line=dict(color="#F59E0B", width=2, dash="dot"),
            )
        )
        fig_cohort.add_hline(y=0, line_dash="dot", line_color="#64748B")
        fig_cohort.update_layout(
            title=f"Equal-Weight Non-Overlapping Cohort Curve ({len(c_df)} Matured Smart-Money + >=70 Signals vs. {summary.benchmark_ticker})",
            xaxis_title="Chronological Cohort Entry",
            yaxis_title="Cumulative Return (%)",
            template="plotly_dark",
            height=340,
            margin=dict(l=25, r=20, t=45, b=30),
            legend=dict(orientation="h", yanchor="bottom", y=1.02),
        )
        st.plotly_chart(fig_cohort, use_container_width=True)
    else:
        st.info(
            "Cohort Curve requires at least 1 matured signal matching **Smart-Money Accumulation + Conviction >= 70** for the selected horizon."
        )

    # 4. Side-by-side Regime & Conviction Tier Attribution Tables
    t1, t2 = st.columns(2)
    def _stats_to_df(stats_list):
        return pd.DataFrame(
            [
                {
                    "Group": rs.group_name,
                    "Signals": rs.signal_count,
                    "Matured": rs.matured_count,
                    "Mean Return %": rs.mean_raw_return_pct,
                    "Mean Alpha %": rs.mean_alpha_pct,
                    "Win Rate %": rs.win_rate_pct,
                    "Beat Bench %": rs.beat_benchmark_rate_pct,
                    "Avg MaxDD 30d %": rs.avg_max_drawdown_30d_pct,
                }
                for rs in stats_list
            ]
        )

    tbl_cfg = {
        "Mean Return %": st.column_config.NumberColumn(format="%+.2f%%"),
        "Mean Alpha %": st.column_config.NumberColumn(format="%+.2f%%"),
        "Win Rate %": st.column_config.NumberColumn(format="%.1f%%"),
        "Beat Bench %": st.column_config.NumberColumn(format="%.1f%%"),
        "Avg MaxDD 30d %": st.column_config.NumberColumn(format="%+.2f%%"),
    }

    with t1:
        st.markdown("#### 📊 Regime Attribution")
        st.dataframe(_stats_to_df(summary.regime_stats), use_container_width=True, hide_index=True, column_config=tbl_cfg)

    with t2:
        st.markdown("#### 🎯 Conviction Tier Attribution")
        st.dataframe(_stats_to_df(summary.conviction_tier_stats), use_container_width=True, hide_index=True, column_config=tbl_cfg)

    # 5. Full Audit Ledger
    st.markdown("#### 🧾 Full Signal Audit Ledger")
    ledger_df = pd.DataFrame(
        [
            {
                "Signal Date": pd.to_datetime(o.signal_date).date(),
                "Ticker": o.ticker,
                "Conviction": int(o.conviction_score),
                "Divergence Regime": o.divergence_regime,
                "Spread": o.divergence_spread,
                "Entry $": o.entry_price,
                "7d Ret %": o.return_7d_pct,
                "7d Alpha %": o.alpha_7d_pct,
                "30d Ret %": o.return_30d_pct,
                "30d Alpha %": o.alpha_30d_pct,
                "MaxDD 30d %": o.max_drawdown_30d_pct,
                "Status": (
                    f"{o.status_30d if use_30 else o.status_7d}" + (" (Demo)" if o.is_demo else "")
                ),
            }
            for o in summary.outcomes
        ]
    )
    st.dataframe(
        ledger_df,
        use_container_width=True,
        hide_index=True,
        column_config={
            "Signal Date": st.column_config.DateColumn("Signal Date", format="YYYY-MM-DD"),
            "Conviction": st.column_config.ProgressColumn("Conviction", min_value=0, max_value=100, format="%d"),
            "Spread": st.column_config.NumberColumn("Spread", format="%+.1f"),
            "Entry $": st.column_config.NumberColumn("Entry $", format="$%.2f"),
            "7d Ret %": st.column_config.NumberColumn("7d Ret %", format="%+.2f%%"),
            "7d Alpha %": st.column_config.NumberColumn("7d Alpha %", format="%+.2f%%"),
            "30d Ret %": st.column_config.NumberColumn("30d Ret %", format="%+.2f%%"),
            "30d Alpha %": st.column_config.NumberColumn("30d Alpha %", format="%+.2f%%"),
            "MaxDD 30d %": st.column_config.NumberColumn("MaxDD 30d %", format="%+.2f%%"),
        },
    )
