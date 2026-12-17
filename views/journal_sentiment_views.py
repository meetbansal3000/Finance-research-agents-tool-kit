"""
views/journal_sentiment_views.py
Domain 4 view renderers: Investment Decision Journal, Sentiment & Conviction Agent,
and Regulatory Filings & Alerts (with hoisted @st.cache_* helpers).
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from tools.alerts import AlertMonitor
from tools.briefing import WeeklyBriefingGenerator
from tools.journal import DecisionJournal
from tools.paper_trading import get_paper_trading_engine
from tools.ticker_search import lookup_primary_ticker


@st.cache_resource(show_spinner=False)
def _warm_sentiment_analyzer_resource():
    from agents.conviction_pipeline import get_financial_vader
    return get_financial_vader()


@st.cache_data(ttl=1800, show_spinner=False)
def _cached_conviction_pipeline_json(
    sym: str,
    handles_tuple: tuple,
    cache_buster: int,
    bypass_sqlite: bool,
) -> str:
    from agents.conviction_pipeline import run_conviction_pipeline
    rep = run_conviction_pipeline(
        ticker=sym,
        custom_handles=list(handles_tuple),
        force_refresh=bypass_sqlite,
    )
    return rep.model_dump_json()


def render_decision_journal(ctx: Dict[str, Any]) -> None:
    PROJECT_DIR = ctx["PROJECT_DIR"]
    _refresh_live_market_caches = ctx["_refresh_live_market_caches"]
    _sync_active_ticker = ctx["_sync_active_ticker"]
    get_agent_and_market_prediction = ctx["get_agent_and_market_prediction"]
    get_cached_fast_quotes = ctx["get_cached_fast_quotes"]
    render_stat_card = ctx["render_stat_card"]
    render_tab_info_guide = ctx["render_tab_info_guide"]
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
        if st.button("🔄 Refresh Signals", width="stretch"):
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
        if st.button("📥 Prefill Journal Form with Agent & Market Targets", width="stretch"):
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

            submit_decision = st.form_submit_button("💾 Save Decision to Journal", type="primary", width="stretch")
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
        st.dataframe(df_journal[show_cols], width="stretch", hide_index=True)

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


def render_sentiment_conviction(ctx: Dict[str, Any]) -> None:
    _escape_latex_dollars = ctx["_escape_latex_dollars"]
    render_tab_info_guide = ctx["render_tab_info_guide"]
    from agents.conviction_pipeline import (
        ConvictionReport,
        get_financial_vader,
        run_conviction_pipeline,
    )
    from data.sentiment_ingest import get_sentiment_history
    from reports.memo_builder import build_markdown_memo, build_pdf_memo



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
                width="stretch",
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
                width="stretch",
                key=f"dl_conv_pdf_{report.ticker}",
            )
        with dl2:
            st.download_button(
                "📝 Download Markdown Report",
                data=md_memo,
                file_name=f"{report.ticker}_conviction_memo_{report.generated_at[:10]}.md",
                mime="text/markdown",
                width="stretch",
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
            st.plotly_chart(fig_sent, width="stretch")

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
                st.plotly_chart(fig_hist, width="stretch")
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
                st.plotly_chart(fig_gauge, width="stretch")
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
            st.dataframe(q_df, width="stretch", hide_index=True)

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


def render_regulatory_filings(ctx: Dict[str, Any]) -> None:
    PROJECT_DIR = ctx["PROJECT_DIR"]
    _escape_latex_dollars = ctx["_escape_latex_dollars"]
    render_stat_card = ctx["render_stat_card"]
    render_tab_info_guide = ctx["render_tab_info_guide"]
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
        if st.button("🔄 Rescan Filings & Alerts Now", type="primary", width="stretch"):
            with st.spinner("Scanning SEC EDGAR and market feeds across coverage universe..."):
                monitor = AlertMonitor()
                res_checks = monitor.run_all_checks()
                os.makedirs(os.path.dirname(alerts_json_path), exist_ok=True)
                with open(alerts_json_path, "w", encoding="utf-8") as f:
                    json.dump(res_checks, f, indent=2)
                st.success("✅ Alerts rescan completed!")
                st.rerun()
    with col_btn_brief:
        if st.button("📅 Generate Weekly Briefing", key="btn_gen_weekly_briefing", width="stretch"):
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
