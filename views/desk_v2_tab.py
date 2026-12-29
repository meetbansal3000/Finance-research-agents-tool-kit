"""
views/desk_v2_tab.py - Desk V2 Institutional Risk, Attribution & Execution UI.

Designed for both local live-desk runs and fresh GitHub/Streamlit Cloud deployments
where local `journal/` runtime dumps do not exist.
"""

from __future__ import annotations

import datetime
import hashlib
import html
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from tools.broker_client import AlpacaBrokerClient
from tools.desk_config import DeskV2Config, load_desk_v2_config
from tools.desk_data_loader import DEFAULT_JOURNAL_DIR, load_desk_v2_dashboard_bundle
from tools.eod_report import generate_eod_report
from tools.promotion_scorecard import evaluate_promotion_scorecard
from tools.risk_budget import is_eod_entry_cutoff_active
from tools.sleeve_tracker import compute_sleeve_attribution
from tools.ui_components import render_stat_card

ET_TZ = ZoneInfo("America/New_York")


def _status_badge_html(label: str, tone: str = "green") -> str:
    palette = {
        "green": ("rgba(16,185,129,0.14)", "rgba(16,185,129,0.38)", "#10B981"),
        "amber": ("rgba(245,158,11,0.14)", "rgba(245,158,11,0.38)", "#F59E0B"),
        "red": ("rgba(244,63,94,0.14)", "rgba(244,63,94,0.38)", "#F43F5E"),
        "slate": ("rgba(148,163,184,0.14)", "rgba(148,163,184,0.35)", "#94A3B8"),
    }
    bg, border, fg = palette.get(tone, palette["slate"])
    return (
        f'<span style="display:inline-flex;align-items:center;gap:6px;padding:4px 10px;'
        f'border-radius:9999px;background:{bg};border:1px solid {border};color:{fg};'
        f'font-size:0.74rem;font-weight:600;font-family:var(--font-mono);margin-right:6px;">{label}</span>'
    )


@st.cache_data(ttl=30, show_spinner=False)
def _cached_fetch_desk_alpaca_snapshot(
    env_fingerprint: str,
    timeout_seconds: float = 3.5,
) -> Dict[str, Any]:
    """Fetch live Alpaca Paper account and positions with 30s TTL cache and strict timeout."""
    client = AlpacaBrokerClient(is_paper=True)
    if not client.is_configured:
        return {"configured": False, "connected": False, "account": None, "positions": [], "error": ""}

    def _fetch() -> Dict[str, Any]:
        acct = client.get_account()
        status_u = str(acct.get("status") or "").upper()
        pos = client.get_positions() if status_u not in ("CONNECTION_ERROR", "SIMULATED_ACTIVE") else []
        return {"account": acct, "positions": pos}

    pool = ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(_fetch)
    try:
        res = fut.result(timeout=max(0.5, float(timeout_seconds)))
    except FuturesTimeoutError:
        pool.shutdown(wait=False, cancel_futures=True)
        return {
            "configured": True,
            "connected": False,
            "account": None,
            "positions": [],
            "error": f"Timed out after {float(timeout_seconds):.1f}s",
        }
    except Exception as exc:
        pool.shutdown(wait=False, cancel_futures=True)
        return {
            "configured": True,
            "connected": False,
            "account": None,
            "positions": [],
            "error": str(exc),
        }
    finally:
        pool.shutdown(wait=False)

    acct = res.get("account") or {}
    pos = list(res.get("positions") or [])
    raw_status = str(acct.get("status") or "").upper()
    connected = bool(acct.get("configured", True)) and raw_status not in ("CONNECTION_ERROR", "SIMULATED_ACTIVE")
    return {
        "configured": True,
        "connected": connected,
        "account": acct if connected else None,
        "positions": pos if connected else [],
        "error": str(acct.get("error") or ""),
    }


def get_desk_alpaca_snapshot(timeout_seconds: float = 3.5) -> Dict[str, Any]:
    """Return cached live Alpaca Paper account & positions, skipping network when keys are absent."""
    client = AlpacaBrokerClient(is_paper=True)
    if not client.is_configured:
        return {"configured": False, "connected": False, "account": None, "positions": [], "error": ""}
    sig_src = f"{client.api_key}:{client.secret_key}:{client.base_url}"
    env_fp = hashlib.sha256(sig_src.encode("utf-8")).hexdigest()[:12]
    return _cached_fetch_desk_alpaca_snapshot(env_fp, timeout_seconds=timeout_seconds)


def render_desk_v2_tab(
    *,
    render_tab_info_guide: Optional[Callable[..., Any]] = None,
    journal_dir: Optional[Path] = None,
    storage: Any = None,
    desk_config: Optional[DeskV2Config] = None,
    include_live_alpaca: Optional[bool] = None,
    key_prefix: str = "dv2",
) -> Dict[str, Any]:
    """
    Render the Desk Risk & Attribution (V2) dashboard tab safely with empty-journal fallbacks.
    Auto-enables live Alpaca Paper reconciliation whenever API keys are configured unless
    explicitly overridden via ``include_live_alpaca``.
    Returns the computed summary dict so smoke tests can verify headless execution directly.
    """
    j_dir = Path(journal_dir) if journal_dir is not None else DEFAULT_JOURNAL_DIR
    cfg = desk_config or load_desk_v2_config()
    bundle = load_desk_v2_dashboard_bundle(journal_dir=j_dir, storage=storage)
    alpaca_configured = bool(AlpacaBrokerClient(is_paper=True).is_configured)
    default_fetch_alpaca = alpaca_configured if include_live_alpaca is None else bool(include_live_alpaca)

    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">🛡️ Desk Risk & Attribution (V2)</div>', unsafe_allow_html=True)
        st.markdown(
            '<div class="meridian-intro">Institutional execution realism (TCA v2), Alpaca-Meridian drift diagnostics, '
            'sector/dollar-beta guardrails, live vs. shadow sleeve attribution, and 20-day paper soak gating.</div>',
            unsafe_allow_html=True,
        )
    with col_info:
        if render_tab_info_guide is not None:
            render_tab_info_guide(
                title="Desk Risk & Attribution (V2)",
                purpose="Single institutional control pane for dual-desk reconciliation, TCA friction, drift, factor caps, and strategy attribution.",
                capabilities=[
                    "Dual-desk Equity & Exposure Reconciliation with explicit Recon Diff ($) detection",
                    "Live vs. Shadow sleeve performance table (ChartEngine, ORB, Auto-Pilot, Manual)",
                    "TCA v2 spread/slippage/borrow breakdown & Alpaca-Meridian drift bps tracking",
                    "Blocked-trade audit log & 20-day Paper Soak promotion gate scorecard",
                ],
                use_case="Verify accounting consistency, factor exposure compliance, and strategy expectancy before scaling capital.",
                methodology="Read-only aggregation via tools/desk_data_loader.py with graceful empty-state fallbacks.",
            )

    if not bundle.get("has_runtime_data"):
        st.info(
            f"Empty-state runtime view (`{bundle.get('storage_backend', 'Local SQLite')}` · no local `journal/` dumps found). "
            "All Desk V2 controls are calibrated and ready; execute paper trades or start the Fast Risk Daemon to populate live metrics."
        )

    col_chk, col_ref = st.columns([4.5, 1.0])
    with col_chk:
        fetch_alpaca = st.checkbox(
            "Query live Alpaca Paper reconciliation (auto-enabled when API keys are configured)",
            value=default_fetch_alpaca,
            key=f"{key_prefix}_query_alpaca",
        )
    with col_ref:
        if st.button(
            "🔄 Refresh Alpaca",
            key=f"{key_prefix}_refresh_alpaca",
            width="stretch",
            disabled=not alpaca_configured,
        ):
            try:
                _cached_fetch_desk_alpaca_snapshot.clear()
            except Exception:
                pass

    alpaca_snap: Dict[str, Any] = {
        "configured": alpaca_configured,
        "connected": False,
        "account": None,
        "positions": [],
        "error": "",
    }
    if fetch_alpaca and alpaca_configured:
        alpaca_snap = get_desk_alpaca_snapshot()

    eod_report = generate_eod_report(
        journal_dir=j_dir,
        portfolio_state=bundle["portfolio"],
        alpaca_account=alpaca_snap.get("account"),
        alpaca_positions=alpaca_snap.get("positions") if alpaca_snap.get("connected") else None,
        drift_summary=(bundle["drift_summaries"][0] if bundle.get("drift_summaries") else {}),
        shadow_trades=bundle.get("shadow_trades") or [],
        blocked_trades=bundle.get("blocked_trades") or [],
        desk_v2_config=cfg,
        skip_alpaca_api=not (fetch_alpaca and alpaca_configured and alpaca_snap.get("connected")),
        persist=False,
    )

    pf = bundle["portfolio"]
    ap_state = (bundle.get("auto_pilot") or {}).get("state") or {}
    cb_info = ap_state.get("daily_circuit_breakers") or {}
    cb_tripped = bool(cb_info.get("tripped", False))
    eod_cutoff_hit, _ = is_eod_entry_cutoff_active(
        now_et=datetime.datetime.now(ET_TZ),
        cutoff_hhmm=cfg.eod_entry_cutoff_et,
        allow_after_hours=False,
    )

    recons = eod_report["reconciliation"]
    alpaca_recon = recons[0]
    meridian_recon = recons[1] if len(recons) > 1 else recons[0]
    pos_recon = eod_report.get("position_reconciliation") or {}

    if alpaca_recon.get("available"):
        alpaca_badge = _status_badge_html(
            f"ALPACA PAPER: LIVE (${alpaca_recon['current_equity']:,.2f})",
            "green",
        )
    elif alpaca_configured and not fetch_alpaca:
        alpaca_badge = _status_badge_html("ALPACA PAPER: PAUSED", "amber")
    elif alpaca_configured and alpaca_snap.get("error"):
        alpaca_badge = _status_badge_html("ALPACA PAPER: CONNECTION ERROR", "red")
    else:
        alpaca_badge = _status_badge_html("ALPACA PAPER: NOT CONFIGURED", "slate")

    badges_html = (
        alpaca_badge
        + _status_badge_html(
            "CIRCUIT BREAKER: TRIPPED" if cb_tripped else "CIRCUIT BREAKER: ARMED",
            "red" if cb_tripped else "green",
        )
        + _status_badge_html(
            f"EOD ENTRY CUTOFF ({cfg.eod_entry_cutoff_et} ET): HALTED"
            if eod_cutoff_hit
            else f"ENTRY WINDOW OPEN (< {cfg.eod_entry_cutoff_et} ET)",
            "amber" if eod_cutoff_hit else "green",
        )
        + _status_badge_html(
            f"SHADOW MODE: {'ON' if cfg.enable_shadow_mode else 'OFF'}",
            "slate",
        )
        + _status_badge_html(
            f"BACKEND: {bundle.get('storage_backend', 'Local SQLite')}",
            "slate",
        )
    )
    st.markdown(f"<div style='margin:6px 0 14px 0;'>{badges_html}</div>", unsafe_allow_html=True)

    if alpaca_configured and fetch_alpaca and alpaca_snap.get("error"):
        st.warning(f"Alpaca Paper lookup degraded gracefully: {html.escape(str(alpaca_snap['error']))}")

    # -------------------------------------------------------------------------
    # SECTION 1: Daily Reconciliation & Exposure Strip
    # -------------------------------------------------------------------------
    st.subheader("1. Daily Reconciliation & Exposure Strip")
    exposures = eod_report["exposure"]
    meridian_exp = exposures[1] if len(exposures) > 1 else exposures[0]
    tca_v2 = eod_report["tca_v2"]

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        st.markdown(
            render_stat_card(
                "Meridian Equity",
                f"${meridian_recon['current_equity']:,.2f}",
                f"{meridian_recon['net_day_usd']:+,.2f} ({meridian_recon['net_day_pct']:+.2f}%)",
                "💼",
                is_positive=meridian_recon["net_day_usd"] >= 0,
                note=f"Start ${meridian_recon['start_equity']:,.0f}",
            ),
            unsafe_allow_html=True,
        )
    with c2:
        st.markdown(
            render_stat_card(
                "Recon Diff ($)",
                f"${meridian_recon['recon_diff_usd']:+,.2f}",
                meridian_recon["status"],
                "⚖️",
                is_positive=meridian_recon["recon_ok"],
                note=f"Realized ${pf.get('total_realized_pnl', 0.0):+,.2f} / Unreal ${pf.get('total_unrealized_pnl', 0.0):+,.2f}",
            ),
            unsafe_allow_html=True,
        )
    with c3:
        st.markdown(
            render_stat_card(
                "TCA v2 Friction",
                f"${tca_v2['total_tca_usd']:,.2f}",
                f"Spread ${tca_v2['spread_cost_usd']:,.2f}",
                "🧾",
                is_positive=True,
                note=f"Slip ${tca_v2['slippage_cost_usd']:,.2f} · Borrow ${tca_v2['borrow_cost_usd']:,.2f}",
            ),
            unsafe_allow_html=True,
        )
    with c4:
        st.markdown(
            render_stat_card(
                "Gross / Net / Beta",
                f"{meridian_exp['gross_x']:.2f}x / {meridian_exp['net_pct']:+.1f}%",
                f"Net Beta {meridian_exp['net_beta_pct']:+.1f}%",
                "🎯",
                is_positive=abs(meridian_exp["net_beta_pct"]) <= (cfg.max_net_beta_exposure * 100.0),
                note=f"Top Sector: {meridian_exp['top_sector']} ({meridian_exp['top_sector_gross_pct']:.1f}%)",
            ),
            unsafe_allow_html=True,
        )

    st.markdown("<div style='height: 0.6rem;'></div>", unsafe_allow_html=True)
    col_r, col_e = st.columns(2)
    with col_r:
        st.caption("Dual-Desk Equity Reconciliation")
        recon_df = pd.DataFrame([
            {
                "Desk": r["desk"],
                "Start Equity": f"${r['start_equity']:,.2f}",
                "Realized P&L": f"${r['realized_pnl']:+,.2f}",
                "Unrealized P&L": f"${r['unrealized_pnl']:+,.2f}",
                "TCA / Fees": f"${r['fees_tca_usd']:,.2f}",
                "Current Equity": f"${r['current_equity']:,.2f}",
                "Recon Diff ($)": f"${r['recon_diff_usd']:+,.2f}",
                "Status": r["status"],
            }
            for r in recons
        ])
        st.dataframe(recon_df, width="stretch", hide_index=True)

    with col_e:
        st.caption("Dual-Desk Exposure & Factor Risk")
        exp_df = pd.DataFrame([
            {
                "Desk": e["desk"],
                "Long ($)": f"${e['long_usd']:,.2f}",
                "Short ($)": f"${e['short_usd']:,.2f}",
                "Gross (x)": f"{e['gross_x']:.2f}x",
                "Net (%)": f"{e['net_pct']:+.2f}%",
                "Net Beta (%)": f"{e['net_beta_pct']:+.2f}%",
                "Top Sector": f"{e['top_sector']} ({e['top_sector_gross_pct']:.1f}%)",
            }
            for e in exposures
        ])
        st.dataframe(exp_df, width="stretch", hide_index=True)

    if alpaca_recon.get("available"):
        acct_meta = alpaca_snap.get("account") or {}
        st.caption(
            f"🦙 **Alpaca Paper Live Account ({html.escape(str(acct_meta.get('status') or 'ACTIVE'))}):** "
            f"Equity `${alpaca_recon['current_equity']:,.2f}` · "
            f"Cash `${float(acct_meta.get('cash_usd') or 0.0):,.2f}` · "
            f"Buying Power `${float(acct_meta.get('buying_power_usd') or 0.0):,.2f}` · "
            f"Position Recon: `{'MATCHED' if pos_recon.get('position_recon_ok') else 'DIFF'}` "
            f"(`{pos_recon.get('matched_symbols', 0)}` matched / "
            f"Alpaca `{pos_recon.get('alpaca_symbols', 0)}` vs Meridian `{pos_recon.get('meridian_symbols', 0)}`)"
        )
        discrepancies = pos_recon.get("discrepancies") or []
        if discrepancies:
            with st.expander(f"⚠️ Alpaca vs Meridian Position Discrepancies ({len(discrepancies)})", expanded=False):
                st.dataframe(pd.DataFrame(discrepancies), width="stretch", hide_index=True)

    # -------------------------------------------------------------------------
    # SECTION 2: Strategy Sleeve Leaderboard
    # -------------------------------------------------------------------------
    st.subheader("2. Strategy Sleeve Leaderboard (Live vs. Shadow)")
    attrib = compute_sleeve_attribution(
        closed_trades=pf.get("closed_trades") or [],
        shadow_trades=bundle.get("shadow_trades") or [],
        config=cfg,
        capital_base=max(1.0, float(pf.get("initial_cash", 100_000.0) or 100_000.0)),
    )
    lb_rows: List[Dict[str, Any]] = []
    for row in attrib["leaderboard"]:
        lb_rows.append({
            "Signal Source": row["signal_source"],
            "Horizon": row["horizon"],
            "Mode": row["execution_mode"].upper(),
            "Trades": row["trade_count"],
            "Win Rate": f"{row['win_rate']:.1f}%",
            "Payoff Ratio": row["payoff_ratio"],
            "Profit Factor": row["profit_factor"],
            "Net Expectancy": f"${row['net_expectancy_usd']:+,.2f}",
            "TCA Drag": f"${row['tca_drag_usd']:,.2f}",
            "Net P&L ($)": f"${row['net_pnl_usd']:+,.2f}",
            "Max DD (%)": f"{row['max_drawdown_pct']:.2f}%",
            "Sharpe": row["sharpe"],
            "Sortino": row["sortino"],
        })
    st.dataframe(pd.DataFrame(lb_rows), width="stretch", hide_index=True)

    # -------------------------------------------------------------------------
    # SECTION 3: Execution, Drift & Risk Controls
    # -------------------------------------------------------------------------
    st.subheader("3. Execution, Drift & Risk Controls")
    d1, d2, d3 = st.columns(3)
    with d1:
        st.caption("Alpaca vs. Meridian Drift Diagnostics")
        drifts = bundle.get("drift_summaries") or []
        if drifts:
            drift_rows = [
                {
                    "Session": str(d.get("session_date") or ""),
                    "Paired Fills": int(d.get("paired_count", 0) or 0),
                    "Mean Slippage (bps)": round(float(d.get("mean_slippage_bps", 0.0) or 0.0), 2),
                    "Mean Latency (s)": round(float(d.get("mean_latency_seconds", 0.0) or 0.0), 2),
                    "P&L Divergence": f"${float(d.get('total_pnl_divergence_usd', 0.0) or 0.0):+,.2f}",
                }
                for d in drifts[:10]
            ]
            st.dataframe(pd.DataFrame(drift_rows), width="stretch", hide_index=True)
        else:
            st.info("No Alpaca-Meridian drift summaries logged yet.")

    with d2:
        st.caption("Exit-Reason Distribution")
        exits = eod_report.get("exit_reason_counts") or {}
        if exits:
            exit_df = pd.DataFrame(
                [{"Exit Reason": k, "Count": v} for k, v in sorted(exits.items(), key=lambda kv: -kv[1])]
            )
            st.dataframe(exit_df, width="stretch", hide_index=True)
        else:
            st.info("No closed trades recorded yet.")

    with d3:
        st.caption("Blocked-Trade Risk Audit Log")
        blocked = bundle.get("blocked_trades") or []
        if blocked:
            blk_df = pd.DataFrame([
                {
                    "Symbol": b.get("symbol", ""),
                    "Side": b.get("side", ""),
                    "Rule": b.get("rule", ""),
                    "Reason": str(b.get("rejection_reason") or "")[:90],
                }
                for b in blocked[:15]
            ])
            st.dataframe(blk_df, width="stretch", hide_index=True)
        else:
            st.info("No risk-blocked trades logged.")

    # -------------------------------------------------------------------------
    # SECTION 4: 20-Day Paper Soak Scorecard
    # -------------------------------------------------------------------------
    st.subheader("4. 20-Day Paper Soak Promotion Scorecard")
    scorecard = bundle.get("scorecard") or {}
    if not scorecard.get("available"):
        scorecard = evaluate_promotion_scorecard(
            journal_dir=j_dir,
            config=cfg,
            portfolio_state=pf,
            drift_summaries=bundle.get("drift_summaries") or [],
            blocked_trades=bundle.get("blocked_trades") or [],
            shadow_trades=bundle.get("shadow_trades") or [],
        )

    sc_status = str(scorecard.get("status", "IN_PROGRESS")).upper()
    sc_msg = (
        f"Scorecard Status: **{sc_status}** · "
        f"Days Completed: `{scorecard.get('trading_days_completed', 0)}/{scorecard.get('target_trading_days', cfg.soak_target_trading_days)}` · "
        f"All Gates Passed: `{scorecard.get('all_gates_passed', False)}`"
    )
    if sc_status == "READY":
        st.success(sc_msg)
    elif sc_status == "BLOCKED":
        st.error(sc_msg)
    else:
        st.info(sc_msg)

    gates = scorecard.get("gates") or []
    if gates:
        st.dataframe(pd.DataFrame(gates), width="stretch", hide_index=True)

    return {
        "rendered": True,
        "has_runtime_data": bool(bundle.get("has_runtime_data")),
        "alpaca_live_enabled": bool(fetch_alpaca),
        "alpaca_connected": bool(alpaca_recon.get("available")),
        "eod_report": eod_report,
        "attribution": attrib,
        "scorecard": scorecard,
    }
