"""
views/watchlist_tab.py - Interactive Watchlist Screener & Divergence Ranker Tab
Reuses `agents.watchlist_screener`, `reports.memo_builder`, and `reports.watchlist_memo`
to evaluate 2..10 tickers side-by-side with 2D Quadrant plotting, click-to-inspect drilldown,
and CSV / Comparison PDF exports.
"""

from __future__ import annotations

import re
from typing import Callable, Optional

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from agents.conviction_pipeline import ConvictionReport
from agents.watchlist_screener import (
    WATCHLIST_PRESETS,
    WatchlistBatchResult,
    parse_and_validate_tickers,
    run_watchlist_screener,
)
from reports.memo_builder import build_pdf_memo
from reports.watchlist_memo import build_watchlist_csv, build_watchlist_pdf


def _default_escape_dollars(text: str) -> str:
    if not text:
        return ""
    return re.sub(r"(?<!\\)\$(?=\d)", r"\\$", text)


_STANCE_COLORS = {
    "High-Conviction Buy": "#10B981",
    "Accumulate / Watchlist": "#38BDF8",
    "Neutral": "#F59E0B",
    "Crowded Risk / Avoid": "#EF4444",
    "Error": "#64748B",
}


def render_watchlist_screener_tab(
    render_tab_info_guide: Optional[Callable] = None,
    escape_dollars_fn: Optional[Callable[[str], str]] = None,
) -> None:
    """Render the dedicated Watchlist Screener & Divergence Ranker view."""
    esc = escape_dollars_fn or _default_escape_dollars

    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">Watchlist Screener & Divergence Ranker</div>', unsafe_allow_html=True)
        st.markdown(
            '<div class="meridian-intro">Batch-score 2 to 10 equities side-by-side by Institutional Conviction and Retail vs. Specialist Sentiment Divergence, with interactive 2D Quadrant mapping and PDF comparison export.</div>',
            unsafe_allow_html=True,
        )
    with col_info:
        if render_tab_info_guide:
            render_tab_info_guide(
                title="Watchlist Screener & Divergence Ranker",
                purpose="Surfacing Smart-Money Accumulation vs. Crowded Retail Euphoria across a 2-to-10 stock universe in one parallel scan.",
                capabilities=[
                    "Cache-first 6-hour SQLite reuse so scanned tickers load instantaneously across reruns",
                    "Bounded worker concurrency + serialized jittered X throttling and automatic HTTP 429/403 circuit breaker",
                    "Interactive Stance/Regime filters, click-to-inspect drill-down drawer, and 2D Sentiment Quadrant scatter plot",
                    "One-click CSV export, Single-Stock PDF Memo, and Watchlist Comparison Executive PDF",
                ],
                use_case="Screen sector peers (AI & Semis, Mag 7, High-Beta Growth) before allocating capital or hedges.",
                methodology="Alpha Rank Score = 70% Conviction Score + 30% Normalized Positive Divergence Bonus (Specialist - Retail).",
            )

    # 1. Controls & Presets
    with st.container(border=True):
        c1, c2, c3, c4 = st.columns([1.2, 2.3, 1.0, 1.1])
        preset_names = list(WATCHLIST_PRESETS.keys())
        with c1:
            selected_preset = st.selectbox(
                "Preset Universe",
                preset_names,
                index=0,
                key="ws_preset_select",
            )
            if st.session_state.get("ws_last_preset") != selected_preset:
                preset_syms = WATCHLIST_PRESETS.get(selected_preset, [])
                if preset_syms:
                    st.session_state["ws_tickers_text"] = ", ".join(preset_syms)
                elif "ws_tickers_text" not in st.session_state:
                    st.session_state["ws_tickers_text"] = "NVDA, AMD, AVGO, MU, TSM"
                st.session_state["ws_last_preset"] = selected_preset

        with c2:
            raw_tickers_str = st.text_input(
                "Tickers (comma-separated, 2–10 max)",
                placeholder="NVDA, AMD, AVGO, MU, TSM, ARM",
                key="ws_tickers_text",
            )
        with c3:
            st.write("")
            bypass_cache = st.toggle(
                "Bypass 6h Cache",
                value=False,
                key="ws_bypass_cache",
            )
        with c4:
            st.write("")
            run_btn = st.button(
                "🚀 Run Screener",
                type="primary",
                use_container_width=True,
                key="ws_run_btn",
            )

    if run_btn:
        try:
            validated_syms, trunc_note = parse_and_validate_tickers(raw_tickers_str)
            if trunc_note:
                st.warning(f"⚠️ {trunc_note}")

            prog_bar = st.progress(0.0, text=f"Initializing batch screener for {len(validated_syms)} tickers...")
            with st.status(f"Screening {len(validated_syms)} equities...", expanded=True) as status_box:
                def _on_ticker_done(completed: int, total: int, row) -> None:
                    frac = max(0.0, min(1.0, completed / max(1, total)))
                    msg = f"Completed {completed}/{total}: {row.ticker} — Conviction {row.conviction_score} ({row.divergence_regime})"
                    if row.status == "ERROR":
                        msg = f"Completed {completed}/{total}: {row.ticker} — Partial Error ({row.error_message})"
                    prog_bar.progress(frac, text=msg)
                    st.write(f"✅ {msg}" if row.status == "OK" else f"⚠️ {msg}")

                batch_res = run_watchlist_screener(
                    tickers_input=validated_syms,
                    preset_name=selected_preset,
                    bypass_cache=bypass_cache,
                    progress_callback=_on_ticker_done,
                )
                status_box.update(
                    label=f"✅ Screened {len(batch_res.rows)} tickers in {batch_res.elapsed_seconds:.1f}s",
                    state="complete",
                    expanded=False,
                )

            st.session_state["watchlist_batch_result_json"] = batch_res.model_dump_json()
        except ValueError as val_err:
            st.error(f"Invalid Watchlist Input: {val_err}")

    saved_batch_json = st.session_state.get("watchlist_batch_result_json")
    if not saved_batch_json:
        st.info("Choose a preset or enter 2–10 comma-separated tickers above and click **🚀 Run Screener** to rank stocks side-by-side by Conviction and Specialist-vs-Retail Divergence.")
        return

    batch = WatchlistBatchResult.model_validate_json(saved_batch_json)
    for w_msg in batch.warnings:
        st.warning(f"⚠️ {w_msg}")

    if not batch.rows:
        st.warning("No screener rows available.")
        return

    # 2. Filters, Sort Selector & Batch Exports
    f1, f2, f3, f4, f5 = st.columns([1.2, 1.3, 1.3, 1.0, 1.2])
    stance_opts = ["All Stances"] + sorted({r.stance for r in batch.rows})
    regime_opts = ["All Regimes"] + sorted({r.divergence_regime for r in batch.rows})
    sort_opts = [
        "Alpha Rank Score",
        "Conviction Score",
        "Divergence (Spec - Ret)",
        "Specialist Sentiment",
        "Retail Sentiment",
        "7d Velocity",
        "Fwd P/E",
        "1M Return %",
    ]
    with f1:
        filter_stance = st.selectbox("Filter Stance", stance_opts, key="ws_filter_stance")
    with f2:
        filter_regime = st.selectbox("Filter Divergence Regime", regime_opts, key="ws_filter_regime")
    with f3:
        sort_by = st.selectbox("Sort Leaderboard By", sort_opts, key="ws_sort_by")
    with f4:
        st.write("")
        csv_data = build_watchlist_csv(batch)
        st.download_button(
            "📥 Download CSV",
            data=csv_data,
            file_name=f"watchlist_screener_{batch.generated_at[:10]}.csv",
            mime="text/csv",
            use_container_width=True,
            key="ws_dl_csv",
        )
    with f5:
        st.write("")
        pdf_comp_bytes = build_watchlist_pdf(batch)
        st.download_button(
            "📄 Watchlist PDF",
            data=pdf_comp_bytes,
            file_name=f"watchlist_comparison_{batch.generated_at[:10]}.pdf",
            mime="application/pdf",
            use_container_width=True,
            key="ws_dl_pdf",
        )

    filtered_rows = list(batch.rows)
    if filter_stance != "All Stances":
        filtered_rows = [r for r in filtered_rows if r.stance == filter_stance]
    if filter_regime != "All Regimes":
        filtered_rows = [r for r in filtered_rows if r.divergence_regime == filter_regime]

    sort_key_map = {
        "Alpha Rank Score": lambda r: (r.status == "OK", r.alpha_rank_score),
        "Conviction Score": lambda r: (r.status == "OK", r.conviction_score),
        "Divergence (Spec - Ret)": lambda r: (r.status == "OK", r.divergence_spread),
        "Specialist Sentiment": lambda r: (r.status == "OK", r.specialist_sentiment),
        "Retail Sentiment": lambda r: (r.status == "OK", r.retail_sentiment),
        "7d Velocity": lambda r: (r.status == "OK", r.sentiment_velocity_7d),
        "Fwd P/E": lambda r: (r.status == "OK", -(r.forward_pe or 9999.0)),
        "1M Return %": lambda r: (r.status == "OK", r.return_1m_pct if r.return_1m_pct is not None else -9999.0),
    }
    filtered_rows.sort(key=sort_key_map.get(sort_by, sort_key_map["Alpha Rank Score"]), reverse=True)

    # 3. Interactive Ranked Leaderboard (st.dataframe with on_select="rerun")
    st.markdown("#### 📊 Ranked Conviction & Sentiment Divergence Leaderboard")
    st.caption("Click any row to open the detailed Thesis, Bull/Bear Debate & Single-Stock PDF Memo drawer below.")

    if not filtered_rows:
        st.info("No rows match the selected filters.")
        return

    df_display = pd.DataFrame(
        [
            {
                "Ticker": r.ticker,
                "Stance": r.stance,
                "Conviction": int(r.conviction_score),
                "Specialist": int(round(r.specialist_sentiment)),
                "Retail": int(round(r.retail_sentiment)),
                "Divergence (Spec - Ret)": int(round(r.divergence_spread)),
                "7d Velocity": int(round(r.sentiment_velocity_7d)),
                "Divergence Regime": r.divergence_regime,
                "Fwd P/E": r.forward_pe,
                "1M Return %": r.return_1m_pct,
            }
            for r in filtered_rows
        ]
    )

    selection_event = st.dataframe(
        df_display,
        use_container_width=True,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key="ws_leaderboard_df",
        column_config={
            "Ticker": st.column_config.TextColumn("Ticker", width="small"),
            "Stance": st.column_config.TextColumn("Stance", width="medium"),
            "Conviction": st.column_config.ProgressColumn("Conviction", min_value=0, max_value=100, format="%d"),
            "Specialist": st.column_config.NumberColumn("Specialist", format="%+d"),
            "Retail": st.column_config.NumberColumn("Retail", format="%+d"),
            "Divergence (Spec - Ret)": st.column_config.NumberColumn("Divergence (Spec - Ret)", format="%+d"),
            "7d Velocity": st.column_config.NumberColumn("7d Velocity", format="%+d"),
            "Divergence Regime": st.column_config.TextColumn("Divergence Regime", width="medium"),
            "Fwd P/E": st.column_config.NumberColumn("Fwd P/E", format="%.1fx"),
            "1M Return %": st.column_config.NumberColumn("1M Return %", format="%+.1f%%"),
        },
    )

    # 4. 2D Sentiment Divergence Quadrant (Plotly Scatter)
    st.markdown("#### 🧭 2D Sentiment Divergence Quadrant")
    ok_rows = [r for r in filtered_rows if r.status == "OK"]
    if ok_rows:
        fig_quad = go.Figure()
        # Subtle quadrant background shading
        fig_quad.add_shape(type="rect", x0=-105, x1=0, y0=0, y1=105, fillcolor="rgba(16,185,129,0.06)", line_width=0)
        fig_quad.add_shape(type="rect", x0=0, x1=105, y0=0, y1=105, fillcolor="rgba(56,189,248,0.06)", line_width=0)
        fig_quad.add_shape(type="rect", x0=0, x1=105, y0=-105, y1=0, fillcolor="rgba(239,68,68,0.06)", line_width=0)
        fig_quad.add_shape(type="rect", x0=-105, x1=0, y0=-105, y1=0, fillcolor="rgba(100,116,139,0.06)", line_width=0)
        fig_quad.add_vline(x=0, line_dash="dash", line_color="#64748B", line_width=1)
        fig_quad.add_hline(y=0, line_dash="dash", line_color="#64748B", line_width=1)

        # Group by Stance for clean legend coloring
        stances_present = list(dict.fromkeys(r.stance for r in ok_rows))
        for stance_name in stances_present:
            grp = [r for r in ok_rows if r.stance == stance_name]
            fig_quad.add_trace(
                go.Scatter(
                    x=[r.retail_sentiment for r in grp],
                    y=[r.specialist_sentiment for r in grp],
                    mode="markers+text",
                    name=stance_name,
                    text=[r.ticker for r in grp],
                    textposition="top center",
                    textfont=dict(size=11, color="#F8FAFC"),
                    marker=dict(
                        size=[max(14, r.conviction_score * 0.48) for r in grp],
                        color=_STANCE_COLORS.get(stance_name, "#94A3B8"),
                        opacity=0.88,
                        line=dict(width=1.5, color="#F8FAFC"),
                    ),
                    customdata=[
                        [r.conviction_score, r.divergence_spread, r.divergence_regime] for r in grp
                    ],
                    hovertemplate=(
                        "<b>%{text}</b><br>"
                        "Retail: %{x:+.1f}<br>"
                        "Specialist: %{y:+.1f}<br>"
                        "Conviction: %{customdata[0]}/100<br>"
                        "Spread: %{customdata[1]:+.1f} (%{customdata[2]})<extra></extra>"
                    ),
                )
            )

        corner_annotations = [
            (-98, 98, "Smart-Money Accumulation (High Alpha)", "left", "top", "#10B981"),
            (98, 98, "Aligned Bullish", "right", "top", "#38BDF8"),
            (98, -98, "Crowded Retail Hype (Caution)", "right", "bottom", "#F87171"),
            (-98, -98, "Consensus Bearish", "left", "bottom", "#94A3B8"),
        ]
        for ax, ay, txt, xanchor, yanchor, clr in corner_annotations:
            fig_quad.add_annotation(
                x=ax, y=ay, text=txt, showarrow=False, xanchor=xanchor, yanchor=yanchor,
                font=dict(size=10, color=clr),
            )

        fig_quad.update_layout(
            xaxis=dict(title="Retail Sentiment (-100 to +100)", range=[-105, 105], zeroline=False),
            yaxis=dict(title="Specialist Sentiment (-100 to +100)", range=[-105, 105], zeroline=False),
            template="plotly_dark",
            height=450,
            margin=dict(l=30, r=30, t=35, b=30),
            legend=dict(orientation="h", yanchor="bottom", y=1.02),
        )
        st.plotly_chart(fig_quad, use_container_width=True)

    # 5. Click-to-Inspect Drill-Down Drawer
    sel_indices = list(getattr(getattr(selection_event, "selection", None), "rows", []) or [])
    if sel_indices:
        idx = sel_indices[0]
        inspected_row = filtered_rows[idx] if 0 <= idx < len(filtered_rows) else filtered_rows[0]
    else:
        inspected_row = filtered_rows[0]

    with st.container(border=True):
        st.markdown(f"#### 🔎 Drill-Down Inspector: **{inspected_row.ticker}** — {inspected_row.company_name}")
        if inspected_row.status == "ERROR" or not inspected_row.report_json:
            st.error(f"Ticker {inspected_row.ticker} returned a partial error: {inspected_row.error_message or 'No detailed report available.'}")
        else:
            rep = ConvictionReport.model_validate_json(inspected_row.report_json)
            top_c1, top_c2, top_c3, top_c4, top_c5 = st.columns(5)
            top_c1.metric("Conviction", f"{rep.verdict.conviction_score}/100", rep.verdict.stance)
            top_c2.metric("Specialist", f"{inspected_row.specialist_sentiment:+.1f}")
            top_c3.metric("Retail", f"{inspected_row.retail_sentiment:+.1f}")
            top_c4.metric("Spread", f"{inspected_row.divergence_spread:+.1f}", inspected_row.divergence_regime)
            with top_c5:
                single_pdf = build_pdf_memo(rep)
                st.download_button(
                    f"📄 {rep.ticker} PDF Memo",
                    data=single_pdf,
                    file_name=f"{rep.ticker}_conviction_memo_{rep.generated_at[:10]}.pdf",
                    mime="application/pdf",
                    use_container_width=True,
                    key=f"ws_dl_single_pdf_{rep.ticker}",
                )

            st.markdown("**Executive Thesis**")
            for b in rep.verdict.executive_thesis:
                st.markdown(f"- {esc(b)}")

            dc1, dc2 = st.columns(2)
            with dc1:
                st.markdown(f"**🐂 Bull Case ({rep.verdict.bull_case.probability_pct}%)**")
                for arg in rep.verdict.bull_case.arguments[:3]:
                    st.markdown(f"- {esc(arg)}")
            with dc2:
                st.markdown(f"**🐻 Bear Case ({rep.verdict.bear_case.probability_pct}%)**")
                for arg in rep.verdict.bear_case.arguments[:3]:
                    st.markdown(f"- {esc(arg)}")

            st.markdown("**🚨 Invalidation Triggers**")
            for trig in rep.verdict.invalidation_triggers:
                st.warning(esc(trig))
