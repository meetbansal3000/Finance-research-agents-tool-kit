"""
views/auto_portfolio_tab.py - Integrated Live Auto-Pilot & Invested Chart Monitor
Zero-latency batched chart monitoring, potential gain/loss alerts, and automated
portfolio execution inside the Meridian Streamlit Terminal.
"""

from __future__ import annotations

import datetime
import html
import os
import subprocess
import sys
from typing import Any, Dict, Optional, Tuple

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from tools.ai_portfolio_committee import load_ai_committee_cache
from tools.alpaca_committee_investor import AlpacaCommitteeInvestor
from tools.alpaca_stream import get_alpaca_stream
from tools.auto_portfolio_chat import collect_system_diagnostics
from tools.auto_portfolio_manager import (
    PROJECT_DIR,
    AutoPilotConfig,
    AutoPortfolioManager,
    clear_chart_cache,
    is_us_market_open,
    load_fast_daemon_status,
    read_recent_auto_logs,
)
from tools.broker_client import AlpacaBrokerClient
from tools.gs_quant_bridge import GsQuantBridge
from tools.paper_trading import PaperTradingEngine, get_paper_trading_engine
from tools.tradingview import get_tradingview_web_url
from views.alpaca_ui_helpers import clear_alpaca_paper_cache, get_alpaca_paper_snapshot

_DAEMON_SCRIPT = os.path.join(PROJECT_DIR, "scripts", "fast_risk_daemon.py")
_DAEMON_STOP_FLAG = os.path.join(PROJECT_DIR, "journal", "fast_daemon.stop")


def _is_pid_alive(pid: Optional[int]) -> bool:
    if not pid or int(pid) <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes
            SYNCHRONIZE = 0x00100000
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                WAIT_TIMEOUT = 0x00000102
                res = ctypes.windll.kernel32.WaitForSingleObject(handle, 0)
                return res == WAIT_TIMEOUT
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def _start_fast_daemon() -> Tuple[bool, str]:
    if not os.path.isfile(_DAEMON_SCRIPT):
        return False, f"Daemon script missing: {_DAEMON_SCRIPT}"
    if os.path.isfile(_DAEMON_STOP_FLAG):
        try:
            os.remove(_DAEMON_STOP_FLAG)
        except Exception:
            pass
    if os.name == "nt":
        venv_pyw = os.path.join(PROJECT_DIR, ".venv", "Scripts", "pythonw.exe")
        venv_py = os.path.join(PROJECT_DIR, ".venv", "Scripts", "python.exe")
        py_exe = venv_pyw if os.path.isfile(venv_pyw) else (venv_py if os.path.isfile(venv_py) else sys.executable)
    else:
        venv_py = os.path.join(PROJECT_DIR, ".venv", "Scripts", "python.exe")
        py_exe = venv_py if os.path.isfile(venv_py) else sys.executable
    kwargs: Dict[str, Any] = {"cwd": PROJECT_DIR}
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        kwargs["startupinfo"] = si
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        [py_exe, _DAEMON_SCRIPT],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **kwargs,
    )
    return True, f"Started Fast Risk Daemon (PID {proc.pid})"


def _stop_fast_daemon() -> None:
    os.makedirs(os.path.dirname(_DAEMON_STOP_FLAG), exist_ok=True)
    with open(_DAEMON_STOP_FLAG, "w", encoding="utf-8") as f:
        f.write("stop\n")


def resolve_alpaca_stream_status(
    in_process_status: Optional[Dict[str, Any]],
    daemon_status: Optional[Dict[str, Any]],
    *,
    daemon_alive: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Resolve Alpaca IEX WebSocket stream status across both the Streamlit process
    and the decoupled Fast Risk Daemon (`daemon_status.alpaca_stream_connected`).
    """
    in_proc = in_process_status or {}
    d_stat = daemon_status or {}
    in_proc_live = bool(in_proc.get("authenticated"))

    if daemon_alive is None:
        pid_val = d_stat.get("pid")
        if pid_val is not None:
            daemon_alive_eff = bool(d_stat.get("running")) and _is_pid_alive(pid_val)
        else:
            daemon_alive_eff = bool(d_stat.get("running"))
    else:
        daemon_alive_eff = bool(daemon_alive)

    daemon_stream_live = bool(d_stat.get("alpaca_stream_connected")) and daemon_alive_eff

    if in_proc_live:
        return {
            "live": True,
            "label": "LIVE",
            "source": "IN_PROCESS",
            "source_label": "In-Process Stream",
            "in_process_live": True,
            "daemon_live": daemon_stream_live,
        }
    if daemon_stream_live:
        return {
            "live": True,
            "label": "LIVE",
            "source": "DAEMON",
            "source_label": "Fast Daemon Stream",
            "in_process_live": False,
            "daemon_live": True,
        }
    return {
        "live": False,
        "label": "STANDBY",
        "source": "NONE",
        "source_label": "Standby",
        "in_process_live": False,
        "daemon_live": False,
    }


def get_alpaca_desk_snapshot(timeout_seconds: float = 3.5) -> Dict[str, Any]:
    """Return cached live Alpaca Paper desk state via the shared UI helper."""
    return get_alpaca_paper_snapshot(
        include_positions=True,
        include_orders=True,
        timeout_seconds=timeout_seconds,
    )


def clear_alpaca_desk_cache() -> None:
    """Invalidate the 30s Alpaca Paper desk snapshot cache (e.g. after order submission/close)."""
    clear_alpaca_paper_cache()


_TRIGGER_BADGES = {
    "STOP_LOSS": "🛑 STOP LOSS",
    "TAKE_PROFIT": "💰 TAKE PROFIT",
    "TRAILING_LOCK": "🔒 TRAILING LOCK",
    "OVERBOUGHT_LOCK": "🔥 RSI LOCK",
    "THETA_CLIFF": "⏳ THETA CLIFF",
    "CHART_BREAKDOWN": "📉 BREAKDOWN",
    "RISK_WARNING": "⚠️ RISK WATCH",
    "PROFIT_RUNNING": "🚀 RUNNING",
    "HOLD": "✅ HOLD",
}


def _build_position_chart(
    symbol: str,
    df_ind: pd.DataFrame,
    ev: Dict[str, Any],
    interval_label: str,
) -> go.Figure:
    """Render compact, responsive Candlestick + EMA9/21 + BB + Stop/Target + RSI14 chart."""
    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.06,
        row_heights=[0.74, 0.26],
    )

    x_vals = df_ind.index
    if {"Open", "High", "Low", "Close"}.issubset(df_ind.columns):
        fig.add_trace(
            go.Candlestick(
                x=x_vals,
                open=df_ind["Open"],
                high=df_ind["High"],
                low=df_ind["Low"],
                close=df_ind["Close"],
                name=symbol,
                increasing_line_color="#10B981",
                decreasing_line_color="#EF4444",
                showlegend=False,
            ),
            row=1,
            col=1,
        )
    else:
        fig.add_trace(
            go.Scatter(
                x=x_vals,
                y=df_ind["Close"],
                name=symbol,
                line=dict(color="#38BDF8", width=2),
            ),
            row=1,
            col=1,
        )

    if "EMA9" in df_ind.columns:
        fig.add_trace(
            go.Scatter(
                x=x_vals,
                y=df_ind["EMA9"],
                name="EMA 9",
                line=dict(color="#38BDF8", width=1.4),
            ),
            row=1,
            col=1,
        )
    if "EMA21" in df_ind.columns:
        fig.add_trace(
            go.Scatter(
                x=x_vals,
                y=df_ind["EMA21"],
                name="EMA 21",
                line=dict(color="#F59E0B", width=1.4),
            ),
            row=1,
            col=1,
        )
    if "BB_UPPER" in df_ind.columns and "BB_LOWER" in df_ind.columns:
        fig.add_trace(
            go.Scatter(
                x=x_vals,
                y=df_ind["BB_UPPER"],
                name="BB Upper",
                line=dict(color="rgba(148,163,184,0.35)", width=1, dash="dot"),
                showlegend=False,
            ),
            row=1,
            col=1,
        )
        fig.add_trace(
            go.Scatter(
                x=x_vals,
                y=df_ind["BB_LOWER"],
                name="BB Lower",
                line=dict(color="rgba(148,163,184,0.35)", width=1, dash="dot"),
                fill="tonexty",
                fillcolor="rgba(148,163,184,0.06)",
                showlegend=False,
            ),
            row=1,
            col=1,
        )

    # Price levels for the invested position
    entry_px = ev.get("entry_price")
    stop_px = ev.get("stop_price")
    target_px = ev.get("target_price")
    trail_px = ev.get("trailing_price")

    if entry_px and entry_px > 0 and ev.get("asset_class") != "Options":
        fig.add_hline(
            y=entry_px,
            line_dash="dot",
            line_color="#E2E8F0",
            annotation_text=f"Entry ${entry_px:,.2f}",
            annotation_position="top left",
            row=1,
            col=1,
        )
    if stop_px and stop_px > 0:
        fig.add_hline(
            y=stop_px,
            line_dash="dash",
            line_color="#EF4444",
            annotation_text=f"Stop ${stop_px:,.2f}",
            annotation_position="bottom left",
            row=1,
            col=1,
        )
    if target_px and target_px > 0:
        fig.add_hline(
            y=target_px,
            line_dash="dash",
            line_color="#10B981",
            annotation_text=f"Target ${target_px:,.2f}",
            annotation_position="top right",
            row=1,
            col=1,
        )
    if trail_px and trail_px > 0:
        fig.add_hline(
            y=trail_px,
            line_dash="dashdot",
            line_color="#FACC15",
            annotation_text=f"Trail Lock ${trail_px:,.2f}",
            annotation_position="bottom right",
            row=1,
            col=1,
        )

    if "RSI14" in df_ind.columns:
        fig.add_trace(
            go.Scatter(
                x=x_vals,
                y=df_ind["RSI14"],
                name="RSI 14",
                line=dict(color="#A78BFA", width=1.5),
                showlegend=False,
            ),
            row=2,
            col=1,
        )
        fig.add_hline(y=70, line_dash="dot", line_color="rgba(239,68,68,0.5)", row=2, col=1)
        fig.add_hline(y=30, line_dash="dot", line_color="rgba(16,185,129,0.5)", row=2, col=1)

    pnl_pct = float(ev.get("unrealized_pnl_pct", 0.0))
    pnl_usd = float(ev.get("unrealized_pnl", 0.0))
    badge = _TRIGGER_BADGES.get(ev.get("trigger_type", "HOLD"), "✅ HOLD")
    opt_note = (
        f" · Opt ${float(ev.get('entry_price') or 0):.2f}→${float(ev.get('current_price') or 0):.2f}"
        if ev.get("asset_class") == "Options"
        else ""
    )
    fig.update_layout(
        title=dict(
            text=(
                f"{ev.get('display_symbol', symbol)} ({ev.get('side', 'BUY')}) · "
                f"{pnl_usd:+,.2f} ({pnl_pct:+.2f}%){opt_note} · {badge} [{interval_label}]"
            ),
            font=dict(size=12),
        ),
        template="plotly_dark",
        height=400,
        margin=dict(l=12, r=12, t=46, b=52),
        xaxis_rangeslider_visible=False,
        legend=dict(orientation="h", yanchor="top", y=-0.12, x=0.5, xanchor="center"),
    )
    fig.update_yaxes(title_text="Price ($)", row=1, col=1)
    fig.update_yaxes(title_text="RSI", range=[10, 95], row=2, col=1)
    return fig


def _render_live_monitor_body(
    mgr: AutoPortfolioManager,
    pe: PaperTradingEngine,
    cfg: AutoPilotConfig,
    force_manual_cycle: bool = False,
    force_fast_tick: bool = False,
    daemon_alive: bool = False,
) -> None:
    """Inner body rendered inside the live fragment for zero-flicker partial updates."""
    should_run_auto = bool((cfg.enabled and not daemon_alive) or force_manual_cycle)
    cooldown = 0.0 if (force_manual_cycle or force_fast_tick) else max(10.0, float(cfg.refresh_seconds) * 0.75)

    if force_fast_tick:
        res = mgr.run_fast_tick(
            execute_trades=True,
            force_after_hours=cfg.allow_after_hours_paper,
        )
    elif daemon_alive and not force_manual_cycle:
        # Daemon is already running the 1-2s risk loop; read disk state & cached charts cleanly
        pf_state = pe.load_portfolio()
        d_stat = load_fast_daemon_status()
        res = {
            "market_open": d_stat.get("market_open", is_us_market_open()),
            "latency_ms": d_stat.get("last_latency_ms", 0.0),
            "total_equity": pf_state.get("total_equity", 0.0),
            "cash_balance": pf_state.get("cash_balance", 0.0),
            "unrealized_pnl": pf_state.get("total_unrealized_pnl", 0.0),
            "actions_taken": d_stat.get("last_actions", []),
            "portfolio_state": pf_state,
        }
    elif should_run_auto:
        res = mgr.run_cycle(
            execute_trades=True,
            force_after_hours=cfg.allow_after_hours_paper,
            min_cooldown_seconds=cooldown,
        )
    else:
        # Read-only fast MTM + chart evaluation without submitting trades
        res = mgr.run_cycle(
            execute_trades=False,
            min_cooldown_seconds=max(10.0, float(cfg.refresh_seconds) * 0.75),
        )

    # If cooldown or fast-tick returned lightweight summary without chart_frames, ensure chart frames & quant committee are ready
    if "chart_frames" not in res or "opportunities" not in res:
        pf_state = res.get("portfolio_state") or pe.load_portfolio()
        persist_ui_state = not daemon_alive
        chart_res = mgr.analyze_invested_charts(
            portfolio_state=pf_state,
            cfg=cfg,
            persist_state=persist_ui_state,
        )
        open_eq_syms = {
            str(p.get("symbol") or "").upper()
            for p in pf_state.get("positions", [])
            if p.get("asset_class") == "Equities"
        }
        opps = mgr.scan_opportunities(
            open_equity_symbols=open_eq_syms,
            persist_state=persist_ui_state,
        )
        spot_map = {
            str(p.get("symbol") or "").upper(): float(p.get("current_price") or 0.0)
            for p in pf_state.get("positions", [])
            if p.get("asset_class") != "Options" and float(p.get("current_price") or 0.0) > 0
        }
        quant_comm = mgr.ai_committee.evaluate_quant_agents(pf_state, spot_prices=spot_map)
        ai_comm = load_ai_committee_cache(mgr.ai_committee.cache_path)
        res = {
            **res,
            "evaluations": chart_res["evaluations"],
            "chart_frames": chart_res["chart_frames"],
            "chart_signals": chart_res["chart_signals"],
            "opportunities": opps,
            "portfolio_state": pf_state,
            "quant_committee": quant_comm,
            "ai_committee": ai_comm,
        }

    market_open = bool(res.get("market_open", is_us_market_open()))
    latency_ms = float(res.get("latency_ms", 0.0) or 0.0)
    actions_taken = list(res.get("actions_taken") or [])
    evaluations = list(res.get("evaluations") or [])
    chart_frames: Dict[str, pd.DataFrame] = res.get("chart_frames") or {}
    opportunities = list(res.get("opportunities") or [])
    quant_comm = res.get("quant_committee") or {}
    ai_comm = res.get("ai_committee") or load_ai_committee_cache(mgr.ai_committee.cache_path)
    pos_ai_map = ai_comm.get("position_verdicts") or {}
    cand_ai_map = ai_comm.get("candidate_verdicts") or {}

    # Status Banner
    mc_ms = float(res.get("mc_compute_ms", 0.0) or 0.0)
    dts_lbl = "ENFORCED" if getattr(cfg, "enforce_day_trader_skill", True) else "OFF"
    gs_lbl = "LOCAL TS" if GsQuantBridge().is_available() else "OFFLINE"
    mode_txt = "LIVE AUTO-PILOT ON" if cfg.enabled else "MONITOR ONLY (Auto-Exec Off)"
    mkt_txt = "US MARKET OPEN" if market_open else ("AFTER-HOURS PAPER ON" if cfg.allow_after_hours_paper else "US MARKET CLOSED")
    ap_snap_banner = get_alpaca_desk_snapshot()
    if ap_snap_banner.get("connected"):
        ap_acct_b = ap_snap_banner.get("account") or {}
        alpaca_banner_html = (
            f"🦙 <b>Alpaca Paper:</b> <code style=\"color:#10B981;\">"
            f"${float(ap_acct_b.get('equity_usd') or 0.0):,.2f} ({html.escape(str(ap_acct_b.get('status') or 'ACTIVE'))})"
            f"</code>"
        )
    elif ap_snap_banner.get("configured"):
        ap_st_b = html.escape(str((ap_snap_banner.get("account") or {}).get("status") or "OFFLINE"))
        alpaca_banner_html = f"🦙 <b>Alpaca Paper:</b> <code style=\"color:#F59E0B;\">{ap_st_b}</code>"
    else:
        alpaca_banner_html = "🦙 <b>Alpaca Paper:</b> <code style=\"color:#94A3B8;\">NOT CONFIGURED</code>"
    st.markdown(
        f"""
        <div style="background:rgba(15,23,42,0.85); border:1px solid rgba(16,185,129,0.35); border-radius:8px; padding:8px 14px; margin-bottom:10px; display:flex; justify-content:space-between; flex-wrap:wrap; gap:10px; font-size:0.80rem;">
            <span>🤖 <b>{mode_txt}</b> · <code>{mkt_txt}</code> · 📘 <b>Day-Trader Skill:</b> <code style="color:#F59E0B;">{dts_lbl}</code> · 📐 <b>gs-quant:</b> <code style="color:#A78BFA;">{gs_lbl}</code></span>
            <span>⚡ <b>Cycle:</b> <code style="color:#10B981;">{latency_ms:,.0f} ms</code> · 🎲 <b>MC Kernel:</b> <code style="color:#38BDF8;">{mc_ms:.2f} ms ({cfg.mc_paths:,} paths)</code> · <b>TF:</b> <code>{cfg.chart_interval}</code></span>
            <span>📊 <b>Equity:</b> <code>${float(res.get('total_equity', 0.0)):,.2f}</code> · <b>Cash:</b> <code>${float(res.get('cash_balance', 0.0)):,.2f}</code> · <b>Unrealized:</b> <code>${float(res.get('unrealized_pnl', 0.0)):+,.2f}</code> · {alpaca_banner_html}</span>
        </div>
        """,
        unsafe_allow_html=True,
    )

    if actions_taken:
        for act in actions_taken:
            if act.get("ok"):
                st.success(f"⚡ Automated Action: {act.get('msg')}")
            else:
                st.warning(f"⚠️ Automated Action Rejected: {act.get('msg')}")

    # 0. Multi-Agent AI Committee & Risk Officer Summary
    var_rep = quant_comm.get("var_report") or {}
    opt_sum = quant_comm.get("options_summary") or {}
    with st.container(border=True):
        mc1, mc2, mc3, mc4 = st.columns([1.4, 1.4, 1.6, 1.2])
        with mc1:
            st.metric(
                "Cross-Asset Risk Officer (1D 99% VaR)",
                f"${float(var_rep.get('var_99_dollar', 0.0)):,.0f}",
                f"{float(var_rep.get('var_99_pct', 0.0)):.2f}% | CVaR: ${float(var_rep.get('cvar_99_dollar', 0.0)):,.0f}",
            )
        with mc2:
            st.metric(
                "Options Greek Strategist",
                f"{opt_sum.get('count', 0)} Contracts",
                f"Theta {float(opt_sum.get('total_theta_daily_usd', 0.0)):+,.2f}/d | Net Δ ${float(opt_sum.get('net_delta_exposure_usd', 0.0)):,.0f}",
            )
        with mc3:
            stance = ai_comm.get("portfolio_stance", "PENDING")
            provider_lbl = f"{ai_comm.get('provider', 'AI Committee')} ({ai_comm.get('model', 'cache')})"
            st.markdown(f"**🧠 AI Committee Stance:** `{stance}`")
            st.caption(ai_comm.get("summary") or f"Source: {provider_lbl}")
        with mc4:
            st.write("")
            if st.button("🧠 Run AI Review Now", key="ap_btn_ai_review_now", width="stretch"):
                with st.spinner("Querying Multi-Agent Committee..."):
                    mgr.ai_committee.run_llm_committee_review(evaluations, opportunities, quant_comm)
                st.toast("✅ Multi-Agent AI Committee review updated!", icon="🧠")
                st.rerun()

    # 1. Potential Gain & Loss Radar across Invested Positions
    st.markdown("#### 🎯 Invested Positions — Gain/Loss & Chart Signal Radar")
    if not evaluations:
        st.info("No open positions currently invested. Enable Auto-Deploy or execute from Opportunities below.")
    else:
        radar_rows = []
        for ev in evaluations:
            ai_pos = pos_ai_map.get(ev["symbol"]) or {}
            ai_lbl = f"{ai_pos.get('action', '—')} ({ai_pos.get('confidence', '')}%)" if ai_pos.get("action") else "—"
            radar_rows.append({
                "ID": ev["position_id"],
                "Symbol": ev["display_symbol"],
                "Class": ev["asset_class"],
                "Side": ev["side"],
                "Entry": f"${ev['entry_price']:,.2f}",
                "Live": f"${ev['current_price']:,.2f}",
                "P&L ($)": f"{ev['unrealized_pnl']:+,.2f}",
                "P&L (%)": f"{ev['unrealized_pnl_pct']:+.2f}%",
                "Peak (%)": f"{ev['peak_pnl_pct']:+.2f}%",
                "To Stop": f"{ev['dist_to_stop_pct']:+.1f}%",
                "To Target": f"{ev['dist_to_target_pct']:+.1f}%",
                "RSI 14": ev["rsi14"],
                "Trend": ev["trend"],
                "MC Win%": f"{float(ev.get('mc_prob_profit_pct', 50.0)):.1f}%",
                "MC Exp%": f"{float(ev.get('mc_expected_return_pct', 0.0)):+.1f}%",
                "MC CVaR95": f"{float(ev.get('mc_cvar_95_pct', 0.0)):.1f}%",
                "Score": ev["momentum_score"],
                "Signal": _TRIGGER_BADGES.get(ev["trigger_type"], ev["trigger_type"]),
                "AI Advice": ai_lbl,
            })
        st.dataframe(pd.DataFrame(radar_rows), width="stretch", hide_index=True)

        # Highlight flagged alerts with 1-click Close
        flagged = [ev for ev in evaluations if ev["should_close"] or ev["trigger_type"] == "RISK_WARNING"]
        if flagged:
            st.markdown("##### 🚨 Active Risk & Profit-Take Alerts")
            for ev in flagged:
                ac1, ac2, ac3 = st.columns([3.5, 1.8, 1.0])
                with ac1:
                    msg_txt = ev["close_reason"] or f"Chart bearish warning ({ev['trend']}, RSI14={ev['rsi14']})"
                    st.markdown(f"**{ev['display_symbol']}** (`{ev['position_id']}`): {msg_txt}")
                with ac2:
                    st.markdown(f"P&L: `{ev['unrealized_pnl']:+,.2f}` (`{ev['unrealized_pnl_pct']:+.2f}%`)")
                with ac3:
                    if st.button("🔴 Close Now", key=f"ap_close_{ev['position_id']}", width="stretch"):
                        ok_c, msg_c, _ = pe.close_position(ev["position_id"], reason=ev["close_reason"] or "Manual Chart Alert Exit")
                        if ok_c:
                            st.toast(msg_c, icon="🟢")
                            st.rerun()
                        else:
                            st.error(msg_c)

        # 2. Live Technical Charts for Invested Positions
        st.markdown("#### 📈 Live Invested Charts (Profit Target, Stop-Loss, Trailing Lock & RSI)")
        c_filt1, c_filt2, c_filt3 = st.columns([2.2, 1.3, 1.2])
        all_pos_labels = [f"{ev['display_symbol']} ({ev['position_id']} · {ev['unrealized_pnl_pct']:+.2f}%)" for ev in evaluations]
        with c_filt1:
            view_mode = st.selectbox(
                "Chart View Mode",
                ["Top 4 Movers / Alerts (Fast Grid)", "All Invested Positions", "Single Position Focus"],
                key="ap_chart_view_mode",
            )
        with c_filt2:
            if view_mode == "Single Position Focus":
                picked_idx = st.selectbox(
                    "Select Invested Position",
                    options=list(range(len(evaluations))),
                    format_func=lambda idx: all_pos_labels[idx],
                    key="ap_single_pos_idx",
                )
            else:
                picked_idx = 0
        with c_filt3:
            st.write("")
            focus_sym = evaluations[picked_idx]["symbol"] if evaluations else "NVDA"
            tv_url = get_tradingview_web_url(focus_sym)
            st.markdown(
                f'<a href="{tv_url}" target="_blank"><button style="width:100%;min-height:2.4rem;border-radius:6px;border:1px solid #334155;background:#0f172a;color:#38BDF8;cursor:pointer;font-weight:600;font-size:0.82rem;">↗ TradingView ({focus_sym})</button></a>',
                unsafe_allow_html=True,
            )

        if view_mode == "Single Position Focus":
            charts_to_render = [evaluations[picked_idx]]
        elif view_mode == "All Invested Positions":
            charts_to_render = evaluations
        else:
            charts_to_render = sorted(
                evaluations,
                key=lambda x: (1 if x["should_close"] else 0, abs(float(x["unrealized_pnl_pct"]))),
                reverse=True,
            )[:4]

        # Render in 2-column responsive grid (1 column on single focus)
        if len(charts_to_render) == 1:
            ev0 = charts_to_render[0]
            df0 = chart_frames.get(ev0["symbol"], pd.DataFrame())
            if not df0.empty:
                st.plotly_chart(_build_position_chart(ev0["symbol"], df0, ev0, cfg.chart_interval), width="stretch")
            else:
                st.warning(f"Intraday chart bars temporarily unavailable for {ev0['symbol']}.")
        else:
            for row_start in range(0, len(charts_to_render), 2):
                cols = st.columns(2)
                for offset in range(2):
                    idx = row_start + offset
                    if idx >= len(charts_to_render):
                        break
                    ev_i = charts_to_render[idx]
                    df_i = chart_frames.get(ev_i["symbol"], pd.DataFrame())
                    with cols[offset]:
                        if not df_i.empty:
                            st.plotly_chart(_build_position_chart(ev_i["symbol"], df_i, ev_i, cfg.chart_interval), width="stretch")
                        else:
                            st.info(f"Chart bars unavailable for {ev_i['symbol']}.")

    # 3. Potential Gain Opportunities Scanner (Zero-Latency Monte Carlo + Econometric & Technical Screener)
    st.markdown("#### 🚀 Potential Gain Setups (Zero-Latency Monte Carlo & Technical Screener)")
    if not opportunities:
        st.info("No live opportunity candidates scanned yet.")
    else:
        opp_rows = []
        for op in opportunities[:12]:
            ai_c = cand_ai_map.get(op["ticker"]) or {}
            ai_c_lbl = f"{ai_c.get('verdict', '—')} ({ai_c.get('confidence', '')}%)" if ai_c.get("verdict") else "—"
            opp_rows.append({
                "Ticker": op["ticker"],
                "Bias": op["bias"],
                "Held": "Yes" if op["already_open"] else "No",
                "Spot": f"${op['spot_price']:,.2f}",
                "MC Win%": f"{float(op.get('mc_prob_profit_pct', op['pop_cf_pct'])):.1f}%",
                "MC Exp EV": f"${float(op.get('mc_expected_pnl_usd', op['expected_pnl_usd'])):+,.0f}",
                "MC CVaR95": f"{float(op.get('mc_cvar_95_pct', -op['cf_var_99_pct'])):.1f}%",
                "MC Sharpe": f"{float(op.get('mc_sharpe_est', 0.0)):.2f}",
                "GS Sharpe": f"{float(op.get('gs_sharpe', 0.0)):.2f}",
                "GS Vol%": f"{float(op.get('gs_vol_pct', 0.0)):.1f}%",
                "GS MaxDD": f"{float(op.get('gs_max_dd_pct', 0.0)):.1f}%",
                "MC Verdict": op.get("mc_verdict", "—"),
                "Half-Kelly": f"{float(op.get('mc_kelly_pct', op['half_kelly_pct'])):.1f}%",
                "RSI 14": op["rsi14"],
                "Trend": op["trend"],
                "News": f"{str(op.get('news_bias', 'NEUTRAL_NEWS')).replace('_NEWS', '')} ({float(op.get('news_sentiment', 0.0)):+.2f})" if int(op.get("news_count", 0) or 0) > 0 else "—",
                "Verdict": op["committee_verdict"],
                "AI Gate": ai_c_lbl,
            })
        st.dataframe(pd.DataFrame(opp_rows), width="stretch", hide_index=True)

        with st.expander("📰 Google News Discovery & AI Committee Due Diligence Feed", expanded=False):
            try:
                from tools.google_news_scraper import get_cached_market_news_intel
                news_intel = get_cached_market_news_intel(ttl_seconds=900.0)
                arts = (news_intel.get("articles") or [])[:12]
                disc_t = news_intel.get("discovered_tickers") or []
                if disc_t:
                    st.caption(f"Discovered Tickers (subject to MC + Technical + AI Committee DD): `{', '.join(disc_t[:15])}`")
                if arts:
                    n_rows = [
                        {
                            "Topic": a.get("topic", "BUSINESS"),
                            "Tickers": ", ".join(a.get("tickers") or []) or "—",
                            "Sentiment": f"{float(a.get('sentiment_score', 0.0)):+.2f}",
                            "Catalysts": ", ".join(a.get("catalysts") or []) or "—",
                            "Headline": a.get("title", ""),
                            "Source": a.get("source") or "Google News",
                        }
                        for a in arts
                    ]
                    st.dataframe(pd.DataFrame(n_rows), width="stretch", hide_index=True)
                else:
                    st.info("No cached Google News articles yet. Run a Full Cycle to refresh.")
            except Exception as exc:
                st.warning(f"News feed unavailable: {exc}")

        approved_candidates = [
            op for op in opportunities
            if not op["already_open"]
            and (
                str(op.get("mc_verdict", "")) in ("MC_STRONG_BUY", "MC_BUY", "MC_STRONG_SHORT", "MC_SELL_SHORT")
                or op["committee_verdict"] == "APPROVED"
            )
        ]
        if approved_candidates:
            q_col1, q_col2, q_col3 = st.columns([1.8, 1.4, 1.3])
            with q_col1:
                chosen_sym = st.selectbox(
                    "Deploy Into Top Approved Setup",
                    options=[op["ticker"] for op in approved_candidates],
                    key="ap_deploy_pick",
                )
            pick_obj = next((op for op in approved_candidates if op["ticker"] == chosen_sym), approved_candidates[0])
            with q_col2:
                deploy_usd = st.number_input(
                    "Allocation ($)",
                    min_value=1000.0,
                    max_value=250000.0,
                    value=float(min(50000.0, max(5000.0, float(res.get("cash_balance", 50000.0)) * 0.5))),
                    step=1000.0,
                    key="ap_deploy_usd",
                )
            with q_col3:
                st.write("")
                st.write("")
                if st.button(f"⚡ Buy {chosen_sym} Now", key="ap_btn_buy_opp", type="primary", width="stretch"):
                    px = float(pick_obj["spot_price"])
                    qty = int(deploy_usd // px) if px > 0 else 0
                    if qty < 1:
                        st.error("Allocation too small for 1 share.")
                    else:
                        ok_b, msg_b, _ = pe.execute_trade(
                            symbol=chosen_sym,
                            asset_class="Equities",
                            side="BUY",
                            quantity=qty,
                            price=px,
                            strategy_type="Auto-Pilot Opportunity Deploy",
                            thesis=f"Manual deploy from Auto-Pilot Opportunity Scanner (POP_CF={pick_obj['pop_cf_pct']}%, EV=${pick_obj['expected_pnl_usd']:,.2f})",
                            invalidation_condition=f"Stop-loss -{cfg.equity_stop_loss_pct:.1f}% or trailing lock -{cfg.trailing_drawdown_pct:.1f}%.",
                            review_date=(datetime.date.today() + datetime.timedelta(days=60)).isoformat(),
                            enforce_journal_gate=True,
                        )
                        if ok_b:
                            st.toast(msg_b, icon="🕒" if str(msg_b).startswith("🕒") else "🟢")
                            st.rerun()
                        else:
                            st.error(msg_b)


def render_auto_portfolio_monitor() -> None:
    """Render the Integrated Auto-Pilot & Chart Monitor section inside My Portfolio & Positions."""
    pe = get_paper_trading_engine()
    mgr = AutoPortfolioManager(engine=pe)
    cfg = mgr.get_config()

    d_stat = load_fast_daemon_status()
    daemon_alive = bool(d_stat.get("running")) and _is_pid_alive(d_stat.get("pid"))

    with st.container(border=True):
        # Fast Risk Daemon Control Strip (independent of browser tab)
        d1, d2, d3 = st.columns([3.2, 1.3, 1.3])
        with d1:
            if daemon_alive:
                d_stream_info = resolve_alpaca_stream_status(
                    get_alpaca_stream().get_status(),
                    d_stat,
                    daemon_alive=daemon_alive,
                )
                d_stream_txt = "🟢 LIVE" if d_stream_info["live"] else "⚪ STANDBY"
                st.markdown(
                    f"🟢 **Fast Risk Daemon ACTIVE** (`PID {d_stat.get('pid')}` · "
                    f"`{d_stat.get('fast_tick_seconds', cfg.fast_tick_seconds)}s` tick · "
                    f"Last: `{float(d_stat.get('last_latency_ms', 0.0)):,.0f} ms` · "
                    f"Ticks: `{d_stat.get('ticks', 0)}` · "
                    f"IEX Stream: **{d_stream_txt}**)"
                )
            else:
                st.markdown("⚪ **Fast Risk Daemon STOPPED** — start it to enforce stops & trailing locks every 2s even when the browser is closed.")
        with d2:
            if not daemon_alive:
                if st.button("🚀 Start Fast Daemon", key="ap_btn_start_daemon", type="primary", width="stretch"):
                    ok_d, msg_d = _start_fast_daemon()
                    if ok_d:
                        st.toast(msg_d, icon="🟢")
                        st.rerun()
                    else:
                        st.error(msg_d)
            else:
                if st.button("⏹ Stop Daemon", key="ap_btn_stop_daemon", width="stretch"):
                    _stop_fast_daemon()
                    st.toast("Stopping Fast Risk Daemon...", icon="🟡")
                    st.rerun()
        with d3:
            fast_tick_clicked = st.button("⚡ Fast Tick (<1s)", key="ap_btn_fast_tick", width="stretch")

        c1, c2, c3, c4, c5 = st.columns([1.3, 1.1, 1.1, 1.2, 1.3])
        with c1:
            enabled_val = st.toggle(
                "🤖 Enable Auto-Pilot",
                value=cfg.enabled,
                key="ap_cfg_enabled",
                help="Continuously monitor live prices/charts and execute stops, profit-locks, and approved setups.",
            )
        with c2:
            refresh_sec = st.selectbox(
                "UI Refresh",
                options=[15, 20, 30, 60],
                index=[15, 20, 30, 60].index(cfg.refresh_seconds) if cfg.refresh_seconds in (15, 20, 30, 60) else 1,
                format_func=lambda s: f"Every {s}s",
                key="ap_cfg_refresh",
            )
        with c3:
            interval_val = st.selectbox(
                "Chart Interval",
                options=["5m", "15m", "1h", "1d"],
                index=["5m", "15m", "1h", "1d"].index(cfg.chart_interval) if cfg.chart_interval in ("5m", "15m", "1h", "1d") else 1,
                key="ap_cfg_interval",
            )
        with c4:
            auto_deploy_val = st.toggle(
                "Auto-Deploy Cash",
                value=cfg.auto_deploy_cash,
                key="ap_cfg_deploy",
            )
        with c5:
            st.write("")
            run_now_clicked = st.button("⚡ Run Full Cycle", key="ap_btn_run_now", type="primary", width="stretch")

        with st.expander("⚙️ Risk, Profit-Lock, Daemon Cadence & After-Hours Settings", expanded=False):
            r1, r2, r3, r4 = st.columns(4)
            with r1:
                stop_pct = st.number_input("Equity Stop-Loss (%)", 2.0, 40.0, float(cfg.equity_stop_loss_pct), 0.5, key="ap_r_stop")
                trail_act = st.number_input("Trailing Lock Trigger (%)", 3.0, 50.0, float(cfg.trailing_activation_pct), 1.0, key="ap_r_tact")
                fast_tick_sec = st.selectbox(
                    "Daemon Fast Tick (s)",
                    options=[1, 2, 3, 5],
                    index=[1, 2, 3, 5].index(cfg.fast_tick_seconds) if cfg.fast_tick_seconds in (1, 2, 3, 5) else 1,
                    key="ap_r_ftick",
                )
            with r2:
                tp_pct = st.number_input("Equity Take-Profit (%)", 5.0, 150.0, float(cfg.equity_take_profit_pct), 1.0, key="ap_r_tp")
                trail_dd = st.number_input("Trailing Pullback (%)", 1.0, 20.0, float(cfg.trailing_drawdown_pct), 0.5, key="ap_r_tdd")
                slow_scan_sec = st.selectbox(
                    "Daemon Full Scan (s)",
                    options=[30, 60, 120],
                    index=[30, 60, 120].index(cfg.slow_scan_seconds) if cfg.slow_scan_seconds in (30, 60, 120) else 1,
                    key="ap_r_sscan",
                )
            with r3:
                rsi_lock = st.number_input("Overbought RSI Lock", 65.0, 95.0, float(cfg.overbought_rsi), 1.0, key="ap_r_rsi")
                cash_res = st.number_input("Cash Reserve ($)", 0.0, 500000.0, float(cfg.cash_reserve_usd), 5000.0, key="ap_r_res")
            with r4:
                after_hrs = st.toggle("Allow Paper Exec After-Hours", value=cfg.allow_after_hours_paper, key="ap_r_afterhrs")
                trail_on = st.toggle("Enable Trailing Profit Lock", value=cfg.enable_trailing_stop, key="ap_r_trail")
                brk_exit = st.toggle("Auto-Exit on Chart Breakdown", value=cfg.enable_chart_breakdown_exit, key="ap_r_brk")
                ai_gate = st.toggle("Enable AI Committee Gate", value=cfg.enable_ai_committee_gate, key="ap_r_aigate")
                news_disc_on = st.toggle("📰 Google News Discovery (Oxylabs)", value=getattr(cfg, "enable_news_discovery", True), key="ap_r_news_disc")
                news_dd_on = st.toggle("🔍 News Due Diligence Gate", value=getattr(cfg, "enable_news_due_diligence", True), key="ap_r_news_dd")
            st.markdown("---")
            mc_c1, mc_c2, mc_c3, mc_c4 = st.columns(4)
            with mc_c1:
                mc_engine_on = st.toggle("🎲 Zero-Latency MC Decisions", value=cfg.enable_mc_decision_engine, key="ap_r_mc_on")
            with mc_c2:
                mc_fast_invest = st.toggle("⚡ Invest on Fast Tick (~0ms)", value=cfg.mc_fast_tick_invest, key="ap_r_mc_fast")
            with mc_c3:
                mc_paths_val = st.selectbox("MC Paths / Ticker", [500, 1000, 2000, 5000], index=[500, 1000, 2000, 5000].index(cfg.mc_paths) if cfg.mc_paths in (500, 1000, 2000, 5000) else 2, key="ap_r_mc_paths")
            with mc_c4:
                mc_min_win = st.number_input("Min MC Win Prob (%)", 45.0, 80.0, float(cfg.mc_min_win_prob_pct), 1.0, key="ap_r_mc_win")
                allow_short_dep = st.toggle("Allow Auto-Short Setups", value=cfg.allow_short_auto_deploy, key="ap_r_mc_short")
            st.markdown("---")
            ap_c1, ap_c2, ap_c3, ap_c4 = st.columns(4)
            with ap_c1:
                mirror_alpaca = st.toggle("🦙 Mirror Auto-Pilot to Alpaca", value=cfg.mirror_to_alpaca, key="ap_r_alpaca_mirror")
            with ap_c2:
                alpaca_brackets = st.toggle("🛡️ Alpaca Bracket Stops", value=cfg.use_alpaca_bracket_orders, key="ap_r_alpaca_bracket")
            with ap_c3:
                enforce_dts = st.toggle("📘 Force Day-Trader Skill", value=getattr(cfg, "enforce_day_trader_skill", True), key="ap_r_dts_force")
            with ap_c4:
                dts_min_rr = st.number_input("Day-Trader Min R:R", 1.0, 5.0, float(getattr(cfg, "day_trader_min_rr", 1.5)), 0.1, key="ap_r_dts_rr")
            st.markdown("---")
            dv_c1, dv_c2, dv_c3, dv_c4 = st.columns(4)
            with dv_c1:
                day_trade_on = st.toggle("⚡ Day-Trading Mode (5m ORB)", value=getattr(cfg, "enable_day_trading_mode", False), key="ap_r_day_trade")
            with dv_c2:
                deriv_on = st.toggle("🎯 Derivatives Auto-Deploy (Options)", value=getattr(cfg, "enable_derivatives_auto_deploy", False), key="ap_r_deriv_on")
            with dv_c3:
                fut_on = st.toggle("🛢️ Futures Auto-Deploy", value=getattr(cfg, "enable_futures_auto_deploy", False), key="ap_r_fut_on")
                lev_etf_on = st.toggle("🚀 Leveraged ETFs (TQQQ/SOXL)", value=getattr(cfg, "enable_leveraged_etfs", False), key="ap_r_lev_etf")
            with dv_c4:
                max_lev_val = st.number_input("Max Leverage (x)", 1.0, 4.0, float(getattr(cfg, "max_leverage_ratio", 1.0)), 0.5, key="ap_r_max_lev")

        period_map = {"5m": "5d", "15m": "5d", "1h": "1mo", "1d": "6mo"}
        cfg_dict = cfg.to_dict()
        cfg_dict.update({
            "enabled": enabled_val,
            "refresh_seconds": int(refresh_sec),
            "fast_tick_seconds": int(fast_tick_sec),
            "slow_scan_seconds": int(slow_scan_sec),
            "allow_after_hours_paper": bool(after_hrs),
            "auto_deploy_cash": bool(auto_deploy_val),
            "enable_trailing_stop": bool(trail_on),
            "enable_chart_breakdown_exit": bool(brk_exit),
            "enable_ai_committee_gate": bool(ai_gate),
            "enable_news_discovery": bool(news_disc_on),
            "enable_news_due_diligence": bool(news_dd_on),
            "enable_mc_decision_engine": bool(mc_engine_on),
            "mc_fast_tick_invest": bool(mc_fast_invest),
            "mc_paths": int(mc_paths_val),
            "mc_min_win_prob_pct": float(mc_min_win),
            "allow_short_auto_deploy": bool(allow_short_dep),
            "mirror_to_alpaca": bool(mirror_alpaca),
            "use_alpaca_bracket_orders": bool(alpaca_brackets),
            "enforce_day_trader_skill": bool(enforce_dts),
            "day_trader_min_rr": float(dts_min_rr),
            "enable_day_trading_mode": bool(day_trade_on),
            "enable_derivatives_auto_deploy": bool(deriv_on),
            "enable_futures_auto_deploy": bool(fut_on),
            "enable_leveraged_etfs": bool(lev_etf_on),
            "max_leverage_ratio": float(max_lev_val),
            "equity_stop_loss_pct": float(stop_pct),
            "equity_take_profit_pct": float(tp_pct),
            "trailing_activation_pct": float(trail_act),
            "trailing_drawdown_pct": float(trail_dd),
            "overbought_rsi": float(rsi_lock),
            "cash_reserve_usd": float(cash_res),
            "chart_interval": str(interval_val),
            "chart_period": period_map.get(str(interval_val), "5d"),
        })
        new_cfg = AutoPilotConfig.from_dict(cfg_dict)
        if new_cfg.to_dict() != cfg.to_dict():
            if new_cfg.chart_interval != cfg.chart_interval:
                clear_chart_cache()
            mgr.update_config(new_cfg)
            cfg = new_cfg

    # Use @st.fragment(run_every=...) so live updates NEVER reload the entire Streamlit app
    if (cfg.enabled or daemon_alive) and hasattr(st, "fragment"):
        @st.fragment(run_every=datetime.timedelta(seconds=int(cfg.refresh_seconds)))
        def _auto_live_fragment() -> None:
            cur_d = load_fast_daemon_status()
            cur_alive = bool(cur_d.get("running")) and _is_pid_alive(cur_d.get("pid"))
            _render_live_monitor_body(
                mgr,
                pe,
                mgr.get_config(),
                force_manual_cycle=run_now_clicked,
                force_fast_tick=fast_tick_clicked,
                daemon_alive=cur_alive,
            )

        _auto_live_fragment()
    else:
        _render_live_monitor_body(
            mgr,
            pe,
            cfg,
            force_manual_cycle=run_now_clicked,
            force_fast_tick=fast_tick_clicked,
            daemon_alive=daemon_alive,
        )

    # Alpaca Paper Live Account & Execution Desk
    ap_client = AlpacaBrokerClient(is_paper=True)
    with st.expander("🦙 Alpaca Paper Live Account & Server-Side Bracket Desk", expanded=ap_client.is_configured):
        if not ap_client.is_configured:
            st.info("Alpaca Paper API credentials not configured (`APCA_API_KEY_ID` / `APCA_API_SECRET_KEY`).")
        else:
            ap_snap = get_alpaca_desk_snapshot()
            ap_acct = ap_snap.get("account") or {}
            ap_pos = ap_snap.get("positions") or []
            ap_orders = ap_snap.get("orders") or []
            d_stat_now = load_fast_daemon_status()
            daemon_alive_now = bool(d_stat_now.get("running")) and _is_pid_alive(d_stat_now.get("pid"))
            ap_stream_info = resolve_alpaca_stream_status(
                get_alpaca_stream().get_status(),
                d_stat_now,
                daemon_alive=daemon_alive_now,
            )
            if ap_snap.get("error"):
                st.warning(f"Alpaca Paper API unavailable (graceful fallback): {html.escape(str(ap_snap['error']))}")
            ak1, ak2, ak3, ak4, ak5 = st.columns(5)
            ak1.metric("Alpaca Equity", f"${float(ap_acct.get('equity_usd') or 0.0):,.2f}", ap_acct.get("status", ""))
            ak2.metric("Alpaca Cash", f"${float(ap_acct.get('cash_usd') or 0.0):,.2f}")
            ak3.metric("Buying Power", f"${float(ap_acct.get('buying_power_usd') or 0.0):,.2f}")
            ak4.metric("Open Positions", len(ap_pos), f"{len(ap_orders)} open orders")
            ak5.metric(
                "IEX Stream",
                ap_stream_info["label"],
                f"{ap_stream_info['source_label']} · Mirror: {'ON' if cfg.mirror_to_alpaca else 'OFF'}",
            )
            if st.button("🔄 Refresh Alpaca Desk", key="ap_alpaca_refresh_btn"):
                clear_alpaca_desk_cache()
                st.rerun()

            oc1, oc2, oc3, oc4, oc5 = st.columns([1.2, 1.0, 1.0, 1.2, 1.4])
            with oc1:
                ap_sym = st.text_input("Alpaca Symbol", value="NVDA", key="ap_alpaca_sym").strip().upper()
            with oc2:
                ap_side = st.selectbox("Side", ["BUY", "SELL"], key="ap_alpaca_side")
            with oc3:
                ap_qty = st.number_input("Shares", min_value=1, max_value=10000, value=10, step=1, key="ap_alpaca_qty")
            with oc4:
                ap_bracket = st.toggle("Bracket SL/TP", value=cfg.use_alpaca_bracket_orders, key="ap_alpaca_brk")
            with oc5:
                st.write("")
                if st.button(f"⚡ Send {ap_side} {ap_sym} to Alpaca", key="ap_alpaca_submit", type="primary", width="stretch"):
                    snaps = ap_client.get_latest_snapshots([ap_sym])
                    ref_px = float(snaps.get(ap_sym) or 0.0)
                    if ap_bracket and ref_px > 0:
                        if ap_side == "BUY":
                            sl = round(ref_px * (1.0 - abs(cfg.equity_stop_loss_pct) / 100.0), 2)
                            tp = round(ref_px * (1.0 + abs(cfg.equity_take_profit_pct) / 100.0), 2)
                        else:
                            sl = round(ref_px * (1.0 + abs(cfg.equity_stop_loss_pct) / 100.0), 2)
                            tp = round(ref_px * (1.0 - abs(cfg.equity_take_profit_pct) / 100.0), 2)
                        ok_ap, msg_ap, _ = ap_client.submit_order(
                            symbol=ap_sym,
                            quantity=float(ap_qty),
                            side=ap_side,
                            order_type="market",
                            time_in_force="day",
                            order_class="bracket",
                            take_profit_price=tp,
                            stop_loss_price=sl,
                        )
                    else:
                        ok_ap, msg_ap, _ = ap_client.submit_order(
                            symbol=ap_sym,
                            quantity=float(ap_qty),
                            side=ap_side,
                            order_type="market",
                            time_in_force="day",
                        )
                    if ok_ap:
                        clear_alpaca_desk_cache()
                        st.toast(msg_ap, icon="🦙")
                        st.rerun()
                    else:
                        st.error(msg_ap)

            if ap_pos:
                st.markdown("##### 📋 Open Alpaca Paper Positions")
                st.dataframe(pd.DataFrame(ap_pos), width="stretch", hide_index=True)
                for p in ap_pos:
                    pc1, pc2 = st.columns([4.0, 1.2])
                    with pc1:
                        st.caption(f"**{p['symbol']}** · {p['side']} {p['quantity']} sh @ `${p['current_price']:,.2f}` · P&L `${p['unrealized_pnl_usd']:+,.2f}` (`{p['unrealized_pnl_pct']:+.2f}%`)")
                    with pc2:
                        if st.button(f"🔴 Close {p['symbol']}", key=f"ap_alpaca_close_{p['symbol']}", width="stretch"):
                            ok_cl, msg_cl, _ = ap_client.close_position(p["symbol"])
                            if ok_cl:
                                clear_alpaca_desk_cache()
                                st.toast(msg_cl, icon="🟢")
                                st.rerun()
                            else:
                                st.error(msg_cl)

            if ap_orders:
                st.markdown("##### 🕒 Open / Queued Alpaca Orders")
                ord_rows = [
                    {
                        "ID": str(o.get("id", ""))[:12],
                        "Symbol": o.get("symbol"),
                        "Side": str(o.get("side", "")).upper(),
                        "Qty": o.get("qty"),
                        "Type": o.get("type"),
                        "Class": o.get("order_class", "simple"),
                        "Status": o.get("status"),
                    }
                    for o in ap_orders
                ]
                st.dataframe(pd.DataFrame(ord_rows), width="stretch", hide_index=True)

            st.markdown("---")
            st.markdown("##### 🛡️ 6-Gate Institutional Committee, cuOpt QP & Day-Trader Skill Planner")
            st.caption("Runs Audited Research Dossiers + ConvictionPipeline + cuOpt PortfolioQPOptimizer + CrossAssetRiskOfficer VaR (<4.0%) + Day-Trader Skill (trader-budget/risk) + ProvenanceLedger.")
            cg1, cg2, cg3 = st.columns([2.6, 1.2, 1.2])
            with cg1:
                comm_cands_str = st.text_input(
                    "Committee Universe (comma-separated)",
                    value="MU, NVDA, META, MSFT, AAPL, GOOGL, AMZN, AVGO, VRTX",
                    key="ap_comm_cands",
                )
            with cg2:
                comm_budget = st.number_input(
                    "QP Budget ($)",
                    min_value=1000.0,
                    max_value=1000000.0,
                    value=float(max(10000.0, float(ap_acct.get("equity_usd") or 100000.0))),
                    step=5000.0,
                    key="ap_comm_budget",
                )
            with cg3:
                comm_min_conv = st.number_input("Min Conviction", 40, 95, 60, 5, key="ap_comm_conv")

            cb1, cb2 = st.columns(2)
            with cb1:
                preview_comm_btn = st.button("🔍 Preview 6-Gate Due Diligence & QP (Dry-Run)", key="ap_comm_preview_btn", width="stretch")
            with cb2:
                exec_comm_btn = st.button("🚀 Execute Committee Plan on Alpaca", key="ap_comm_exec_btn", width="stretch")

            if preview_comm_btn or exec_comm_btn:
                cand_list = [s.strip().upper() for s in comm_cands_str.split(",") if s.strip()]
                with st.spinner("Running 6-Gate Research, Conviction, cuOpt QP & Risk Officer Audit..."):
                    investor = AlpacaCommitteeInvestor(
                        broker=ap_client,
                        budget_usd=float(comm_budget),
                        min_conviction_score=int(comm_min_conv),
                    )
                    comm_rep = investor.run_committee_rebalance(
                        candidate_tickers=cand_list,
                        dry_run=bool(preview_comm_btn and not exec_comm_btn),
                        cancel_unaudited_open_orders=bool(exec_comm_btn),
                    )
                st.session_state["ap_last_committee_report"] = {
                    "status": comm_rep.status,
                    "error": comm_rep.error,
                    "approved": comm_rep.approved_tickers,
                    "rejected": comm_rep.rejected_tickers,
                    "order_plans": comm_rep.order_plans,
                    "risk_gate_passed": comm_rep.risk_gate_passed,
                    "risk_result": comm_rep.risk_result,
                    "ledger_ids": comm_rep.ledger_ids,
                }
                if exec_comm_btn and comm_rep.submitted_orders:
                    st.toast(f"✅ Submitted {len(comm_rep.submitted_orders)} committee-gated bracket orders!", icon="🦙")

            saved_comm = st.session_state.get("ap_last_committee_report")
            if saved_comm:
                vm = (saved_comm.get("risk_result") or {}).get("var_metrics") or {}
                st.caption(
                    f"Status: `{saved_comm.get('status')}` · Approved: `{', '.join(saved_comm.get('approved') or []) or 'None'}` · "
                    f"1D 99% VaR: `{vm.get('var_99_pct', 'N/A')}%` (`{'PASS' if saved_comm.get('risk_gate_passed') else 'FAIL'}`) · "
                    f"Ledger: `{', '.join(saved_comm.get('ledger_ids') or [])}`"
                )
                if saved_comm.get("order_plans"):
                    st.dataframe(pd.DataFrame(saved_comm["order_plans"]), width="stretch", hide_index=True)
                if saved_comm.get("rejected"):
                    with st.expander("Rejected Candidates (Failed Due Diligence Gates)", expanded=False):
                        for sym, reason in saved_comm["rejected"].items():
                            st.caption(f"• **{sym}**: {reason}")

    # Direct Conversational Portfolio Manager & Real-Time Diagnostics
    st.markdown("---")
    render_auto_portfolio_chat_panel(
        active_ticker=st.session_state.get("active_ticker", "NVDA"),
        key_prefix="ap_tab_chat",
        compact=False,
    )

    # Recent Automation Log
    with st.expander("Automation Cycle Audit Log", expanded=False):
        logs = read_recent_auto_logs(limit=15)
        if not logs:
            st.caption("No automation cycles logged yet.")
        else:
            log_rows = [
                {
                    "Timestamp ET": str(r.get("timestamp_et", ""))[:19],
                    "Market Open": r.get("market_open", False),
                    "Latency (ms)": r.get("latency_ms", "—"),
                    "Equity": f"${float(r.get('total_equity', 0.0)):,.2f}",
                    "Cash": f"${float(r.get('cash_balance', 0.0)):,.2f}",
                    "Unrealized P&L": f"${float(r.get('unrealized_pnl', 0.0)):+,.2f}",
                    "Actions": len(r.get("actions_taken") or []),
                }
                for r in logs
            ]
            st.dataframe(pd.DataFrame(log_rows), width="stretch", hide_index=True)


def render_auto_portfolio_chat_panel(
    active_ticker: str = "NVDA",
    key_prefix: str = "ap_chat",
    compact: bool = False,
) -> None:
    """
    Render the direct conversational chat with Meridian (Autonomous Portfolio Manager),
    backed by AutoPortfolioManager, AIPortfolioCommittee, CrossAssetRiskOfficer,
    OptionsGreekStrategist, and live journal diagnostics.
    """
    from agents.voice_agent import VoiceDeskAgent

    msg_key = f"{key_prefix}_messages"
    if msg_key not in st.session_state:
        st.session_state[msg_key] = []

    st.markdown("#### Meridian Chat & Diagnostics")
    st.caption(
        "Say or type 'Meridian, buy NVDA at 135 and sell at 160' (auto-researches unless you say 'no research'), "
        "'Why did you invest in this stock?', or ask what went wrong in the app."
    )

    diag = collect_system_diagnostics(active_ticker=active_ticker)
    issue_count = len(diag.get("issues") or [])
    status_label = f"{issue_count} diagnostic item(s)" if issue_count else "System healthy"
    st.caption(
        f"Focus: `{diag['active_ticker']}` · Book: `${diag['portfolio']['total_equity']:,.2f}` · "
        f"Daemon: `{'RUNNING' if diag['daemon']['running'] else 'STANDBY'}` · "
        f"Blocked Orders: `{diag['blocked_trades_count']}` · Status: `{status_label}`"
    )

    qp_cols = st.columns(3)
    quick_prompts = [
        ("Thesis" if compact else "Why this stock?", f"Meridian, tell me why you invested in {diag['active_ticker']}"),
        ("Errors" if compact else "Where did things go wrong?", "Meridian, where did things go wrong in the app, daemon, or blocked trades?"),
        ("Next" if compact else "What should we do next?", "Meridian, what should we do next with our portfolio and active ticker?"),
    ]
    triggered_q = None
    for idx, (btn_lbl, prompt_txt) in enumerate(quick_prompts):
        with qp_cols[idx]:
            if st.button(btn_lbl, key=f"{key_prefix}_qp_{idx}", width="stretch"):
                triggered_q = prompt_txt

    with st.form(key=f"{key_prefix}_form", clear_on_submit=True):
        c_in, c_send = st.columns([3.2, 1.3] if compact else [4.2, 1.0])
        with c_in:
            user_prompt = st.text_input(
                "Ask Meridian",
                placeholder="e.g. 'Meridian, why did you invest in this stock?' or 'Meridian, invest in NVDA'",
                label_visibility="collapsed",
                key=f"{key_prefix}_input",
            )
        with c_send:
            submitted = st.form_submit_button("Ask", width="stretch")

    final_q = triggered_q or (user_prompt.strip() if submitted and user_prompt.strip() else None)
    if final_q:
        v_agent = VoiceDeskAgent()
        res = v_agent.handle_utterance(
            final_q,
            active_ticker=active_ticker,
            watchlist=st.session_state.get("watchlist"),
            history=st.session_state[msg_key],
            use_llm=True,
        )
        meta = res.get("advisor_meta") or {}
        meta_lbl = (
            f"{meta['provider']} ({meta.get('model', '')}) · {meta.get('latency_ms', 0)} ms"
            if meta.get("provider")
            else f"Meridian Intent: {res.get('intent', 'CHAT')}"
        )
        st.session_state[msg_key].append({"role": "user", "content": final_q})
        st.session_state[msg_key].append(
            {
                "role": "assistant",
                "content": res["reply"],
                "meta": meta_lbl,
            }
        )

    history = st.session_state[msg_key]
    visible_turns = history[-4:] if compact else history[-8:]
    for turn in visible_turns:
        role_lbl = "You" if turn["role"] == "user" else "Meridian"
        with st.container(border=True):
            st.markdown(f"**{role_lbl}**")
            st.markdown(turn["content"])
            if turn.get("meta"):
                st.caption(turn["meta"])

    if history and st.button("Clear Chat", key=f"{key_prefix}_clear"):
        st.session_state[msg_key] = []
        st.rerun()
