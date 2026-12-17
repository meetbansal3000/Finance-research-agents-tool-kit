"""
views/chart_desk_tab.py - Hybrid Chart Engine & Paper-Trading Desk Tab

Dual-Charting UI:
  1. Live Paper-Trading Desk (TradingView Lightweight Charts v5 with Plotly fallback):
     - Interactive candlesticks, EMAs (9/21/50/200), S/R zones, Entry/SL/TP lines
     - US Equities/ETFs ticker selector (synced with journal/dynamic_watchlist.json)
     - Custom Timeframe & Lookback editor persisted to config/chart_desk_config.json
     - Analyze Chart Now button + Semi-Auto Pending Trade Ticket (Approve / Reject)
     - Per-Ticker Auto-Paper Toggle persisted to config/chart_desk_config.json
     - AI Provider Router Health (manual priority reorder, active provider, cooldowns, failovers)
     - Risk & Freshness Banner (US market hours, bar age, daily drawdown %, positions / 5, kill-switch)
  2. Forecast & Diagnostics Panel (Plotly):
     - Interactive probabilistic forecast cone (p10-p90)
     - Detected patterns & Vision-LLM structured critique + rendered PNG snapshot preview
     - Historical accuracy table queried from `chart_analyses`
"""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from data.storage import get_storage
from tools.broker_client import is_kill_switch_active
from tools.chart_engine import (
    ChartAnalysisResult,
    analyze_ticker_chart,
    compute_indicators,
)
from tools.chart_strategy_engine import (
    ALERTS_KILL_SWITCH_PATH,
    MAX_CONCURRENT_POSITIONS,
    MAX_DAILY_DRAWDOWN_PCT,
    STRATEGY_NAMES,
    approve_pending_setup,
    process_chart_analysis,
    reject_pending_setup,
    trip_kill_switch,
)
from tools.llm_router import enforce_paper_safety_env, get_llm_router, get_provider_health
from tools.market_data_feed import (
    VALID_INTERVALS,
    VALID_LOOKBACKS,
    UnsupportedAssetError,
    fetch_us_equity_bars,
    get_effective_ticker_timeframe,
    is_us_regular_market_hours,
    load_chart_desk_config,
    normalize_us_equity_ticker,
    save_chart_desk_config,
)
from tools.paper_trading import PaperTradingEngine

try:
    from lightweight_charts_v5 import lightweight_charts_v5_component

    HAS_LIGHTWEIGHT_CHARTS = True
except Exception:
    lightweight_charts_v5_component = None  # type: ignore[assignment]
    HAS_LIGHTWEIGHT_CHARTS = False

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DYNAMIC_WATCHLIST_PATH = PROJECT_ROOT / "journal" / "dynamic_watchlist.json"
CHART_SNAPSHOT_DIR = PROJECT_ROOT / "data" / "chart_snapshots"
DEFAULT_FALLBACK_TICKERS = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "TSLA", "AMD", "AMZN"]


def _default_escape_dollars(text: str) -> str:
    if not text:
        return ""
    return text.replace("$", "\\$")


def load_dynamic_watchlist_tickers(path: Optional[Path] = None) -> List[str]:
    """Load unique US Equity/ETF tickers from `journal/dynamic_watchlist.json`."""
    wl_path = Path(path) if path is not None else DYNAMIC_WATCHLIST_PATH
    candidates: List[str] = []
    if wl_path.exists():
        try:
            raw = json.loads(wl_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key in ("longs", "shorts", "tickers", "watchlist"):
                    vals = raw.get(key)
                    if isinstance(vals, list):
                        candidates.extend(str(v) for v in vals)
            elif isinstance(raw, list):
                candidates.extend(str(v) for v in raw)
        except Exception:
            pass

    seen = set()
    cleaned: List[str] = []
    for sym in candidates:
        try:
            norm = normalize_us_equity_ticker(sym, target="yfinance")
            if norm not in seen:
                seen.add(norm)
                cleaned.append(norm)
        except UnsupportedAssetError:
            continue

    return cleaned or list(DEFAULT_FALLBACK_TICKERS)


def _format_lwc_time(ts: Any) -> int:
    """Convert Timestamp/datetime to UTC epoch seconds for Lightweight Charts v5."""
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize(dt.timezone.utc)
    else:
        t = t.tz_convert(dt.timezone.utc)
    return int(t.timestamp())


def build_lightweight_charts_payload(
    df: pd.DataFrame,
    analysis: Optional[ChartAnalysisResult] = None,
    active_setup: Optional[Dict[str, Any]] = None,
    interval: str = "1h",
) -> List[Dict[str, Any]]:
    """Build TradingView Lightweight Charts v5 `charts` payload with EMAs, S/R zones, and Entry/SL/TP."""
    ind_df = compute_indicators(df, interval=interval)
    candles: List[Dict[str, Any]] = []
    ema_series_data: Dict[str, List[Dict[str, Any]]] = {
        "ema_9": [],
        "ema_21": [],
        "ema_50": [],
        "ema_200": [],
    }

    for idx, row in ind_df.iterrows():
        t_val = _format_lwc_time(idx)
        candles.append(
            {
                "time": t_val,
                "open": round(float(row["Open"]), 4),
                "high": round(float(row["High"]), 4),
                "low": round(float(row["Low"]), 4),
                "close": round(float(row["Close"]), 4),
            }
        )
        for col in ema_series_data:
            val = row.get(col)
            if pd.notna(val):
                ema_series_data[col].append({"time": t_val, "value": round(float(val), 4)})

    series_list: List[Dict[str, Any]] = []
    candle_entry: Dict[str, Any] = {
        "type": "Candlestick",
        "data": candles,
        "options": {
            "upColor": "#30D158",
            "downColor": "#FF453A",
            "borderVisible": False,
            "wickUpColor": "#30D158",
            "wickDownColor": "#FF453A",
        },
    }

    if candles and analysis is not None:
        t_start = candles[0]["time"]
        t_end = candles[-1]["time"]
        rectangles: List[Dict[str, Any]] = []
        for z in (analysis.support_zones or [])[:3]:
            rectangles.append(
                {
                    "startTime": t_start,
                    "startPrice": round(float(z.low), 4),
                    "endTime": t_end,
                    "endPrice": round(float(z.high), 4),
                    "fillColor": "rgba(48, 209, 88, 0.14)",
                    "borderColor": "rgba(48, 209, 88, 0.55)",
                    "borderWidth": 1,
                }
            )
        for z in (analysis.resistance_zones or [])[:3]:
            rectangles.append(
                {
                    "startTime": t_start,
                    "startPrice": round(float(z.low), 4),
                    "endTime": t_end,
                    "endPrice": round(float(z.high), 4),
                    "fillColor": "rgba(255, 69, 58, 0.14)",
                    "borderColor": "rgba(255, 69, 58, 0.55)",
                    "borderWidth": 1,
                }
            )
        if rectangles:
            candle_entry["rectangles"] = rectangles

    series_list.append(candle_entry)

    ema_styles = {
        "ema_9": ("#2997FF", 1),
        "ema_21": ("#FF9F0A", 1),
        "ema_50": ("#BF5AF2", 2),
        "ema_200": ("#E5E5EA", 2),
    }
    for col, (color, width) in ema_styles.items():
        if ema_series_data[col]:
            series_list.append(
                {
                    "type": "Line",
                    "data": ema_series_data[col],
                    "options": {
                        "color": color,
                        "lineWidth": width,
                        "priceLineVisible": False,
                        "lastValueVisible": False,
                    },
                }
            )

    if candles and active_setup:
        t_first = candles[0]["time"]
        t_last = candles[-1]["time"]
        bracket_lines = [
            ("entry", active_setup.get("entry") or active_setup.get("entry_price"), "#2997FF"),
            ("stop_loss", active_setup.get("stop_loss"), "#FF453A"),
            ("take_profit", active_setup.get("take_profit"), "#30D158"),
        ]
        for label, price_val, color in bracket_lines:
            if price_val is not None and float(price_val) > 0:
                p_float = round(float(price_val), 4)
                series_list.append(
                    {
                        "type": "Line",
                        "data": [
                            {"time": t_first, "value": p_float},
                            {"time": t_last, "value": p_float},
                        ],
                        "options": {
                            "color": color,
                            "lineWidth": 2,
                            "lineStyle": 2,
                            "title": label.upper(),
                            "priceLineVisible": True,
                            "lastValueVisible": True,
                        },
                    }
                )

    return [{"series": series_list, "height": 480}]


def build_plotly_candlestick_fallback(
    df: pd.DataFrame,
    ticker: str,
    interval: str,
    analysis: Optional[ChartAnalysisResult] = None,
    active_setup: Optional[Dict[str, Any]] = None,
) -> go.Figure:
    """Automatic Plotly candlestick fallback displaying EMAs, S/R zones, and Entry/SL/TP lines."""
    ind_df = compute_indicators(df, interval=interval)
    fig = go.Figure()
    fig.add_trace(
        go.Candlestick(
            x=ind_df.index,
            open=ind_df["Open"],
            high=ind_df["High"],
            low=ind_df["Low"],
            close=ind_df["Close"],
            name=ticker,
            increasing_line_color="#30D158",
            decreasing_line_color="#FF453A",
        )
    )
    for col, label, color in (
        ("ema_9", "EMA 9", "#2997FF"),
        ("ema_21", "EMA 21", "#FF9F0A"),
        ("ema_50", "EMA 50", "#BF5AF2"),
        ("ema_200", "EMA 200", "#E5E5EA"),
    ):
        fig.add_trace(
            go.Scatter(
                x=ind_df.index,
                y=ind_df[col],
                mode="lines",
                name=label,
                line=dict(color=color, width=1.4),
            )
        )

    if analysis is not None:
        for idx, z in enumerate((analysis.support_zones or [])[:3]):
            fig.add_hrect(
                y0=z.low,
                y1=z.high,
                fillcolor="rgba(48, 209, 88, 0.14)",
                line_width=0,
                annotation_text=f"S{idx + 1}" if idx == 0 else None,
            )
        for idx, z in enumerate((analysis.resistance_zones or [])[:3]):
            fig.add_hrect(
                y0=z.low,
                y1=z.high,
                fillcolor="rgba(255, 69, 58, 0.14)",
                line_width=0,
                annotation_text=f"R{idx + 1}" if idx == 0 else None,
            )

    if active_setup:
        for label, key, color in (
            ("Entry", "entry", "#2997FF"),
            ("Stop-Loss", "stop_loss", "#FF453A"),
            ("Take-Profit", "take_profit", "#30D158"),
        ):
            val = active_setup.get(key) or (active_setup.get("entry_price") if key == "entry" else None)
            if val is not None and float(val) > 0:
                fig.add_hline(
                    y=float(val),
                    line_dash="dash",
                    line_color=color,
                    annotation_text=f"{label}: ${float(val):.2f}",
                )

    fig.update_layout(
        title=f"{ticker} ({interval}) — Price Action, EMAs & Levels",
        template="plotly_dark",
        paper_bgcolor="#0E0E12",
        plot_bgcolor="#0E0E12",
        height=480,
        xaxis_rangeslider_visible=False,
        margin=dict(l=12, r=12, t=42, b=12),
    )
    return fig


def build_plotly_forecast_cone(analysis: ChartAnalysisResult) -> go.Figure:
    """Build interactive Plotly probabilistic forecast cone (p10-p90) from ChartAnalysisResult."""
    fc = analysis.forecast
    horizons = sorted(fc.horizons, key=lambda h: h.horizon_bars)
    x_vals = [0] + [h.horizon_bars for h in horizons]
    p10 = [fc.current_price] + [h.p10 for h in horizons]
    p25 = [fc.current_price] + [h.p25 for h in horizons]
    p50 = [fc.current_price] + [h.p50 for h in horizons]
    p75 = [fc.current_price] + [h.p75 for h in horizons]
    p90 = [fc.current_price] + [h.p90 for h in horizons]

    fig = go.Figure()
    fig.add_trace(go.Scatter(x=x_vals, y=p90, mode="lines", line=dict(width=0), showlegend=False, name="p90"))
    fig.add_trace(
        go.Scatter(
            x=x_vals,
            y=p10,
            mode="lines",
            line=dict(width=0),
            fill="tonexty",
            fillcolor="rgba(41, 151, 255, 0.16)",
            name="p10–p90 Cone",
        )
    )
    fig.add_trace(go.Scatter(x=x_vals, y=p75, mode="lines", line=dict(width=0), showlegend=False, name="p75"))
    fig.add_trace(
        go.Scatter(
            x=x_vals,
            y=p25,
            mode="lines",
            line=dict(width=0),
            fill="tonexty",
            fillcolor="rgba(41, 151, 255, 0.30)",
            name="p25–p75 Core",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=x_vals,
            y=p50,
            mode="lines+markers",
            line=dict(color="#2997FF", width=2.5),
            name="p50 Median",
        )
    )
    fig.add_hline(
        y=analysis.invalidation_level,
        line_dash="dot",
        line_color="#FF453A",
        annotation_text=f"Invalidation: ${analysis.invalidation_level:.2f}",
    )
    fig.update_layout(
        title=f"{analysis.ticker} Probabilistic Forecast Cone (Up Prob: {fc.directional_probability_up * 100:.1f}%)",
        xaxis_title="Bars Ahead",
        yaxis_title="Projected Price ($)",
        template="plotly_dark",
        paper_bgcolor="#0E0E12",
        plot_bgcolor="#0E0E12",
        height=360,
        margin=dict(l=12, r=12, t=42, b=12),
    )
    return fig


def _render_risk_and_freshness_banner(
    paper_engine: PaperTradingEngine,
    freshness: Optional[Dict[str, Any]],
) -> None:
    """Render top Risk & Freshness Banner with market hours, bar age, drawdown, positions, and kill switch."""
    safety = enforce_paper_safety_env()
    pf = paper_engine.load_portfolio()
    equity = float(pf.get("total_equity", paper_engine.initial_capital))
    positions = pf.get("positions", []) or []
    open_count = len(positions)

    if "chart_desk_day_start_equity" not in st.session_state:
        st.session_state["chart_desk_day_start_equity"] = float(
            pf.get("initial_capital", paper_engine.initial_capital) or equity
        )
    day_start = float(st.session_state["chart_desk_day_start_equity"] or equity)
    dd_pct = max(0.0, (day_start - equity) / day_start) if day_start > 0 else 0.0

    in_rth = is_us_regular_market_hours()
    killed, kill_reason = is_kill_switch_active()

    bar_status = (freshness or {}).get("status", "UNKNOWN")
    bar_age = (freshness or {}).get("age_seconds")
    age_label = f"{bar_age:.0f}s" if isinstance(bar_age, (int, float)) else "N/A"

    with st.container(border=True):
        c1, c2, c3, c4, c5, c6 = st.columns([1.1, 1.1, 1.1, 1.0, 1.2, 1.2])
        with c1:
            st.metric("Paper Mode", "PAPER ONLY" if safety["paper_only_enforced"] else "GUARDED")
        with c2:
            st.metric("US Market Hours", "OPEN (RTH)" if in_rth else "OFF HOURS")
        with c3:
            st.metric("Last Bar Age", age_label, delta=bar_status)
        with c4:
            st.metric("Open Positions", f"{open_count} / {MAX_CONCURRENT_POSITIONS}")
        with c5:
            st.metric(
                "Daily Drawdown",
                f"{dd_pct * 100:.2f}%",
                delta=f"Limit {MAX_DAILY_DRAWDOWN_PCT * 100:.1f}%",
                delta_color="inverse" if dd_pct >= MAX_DAILY_DRAWDOWN_PCT else "normal",
            )
        with c6:
            st.markdown(f"**Kill Switch:** {'🔴 ACTIVE' if killed else '🟢 ARMED'}")
            if killed:
                if st.button("Reset Kill Switch", key="btn_reset_kill_switch", width="stretch"):
                    os.environ.pop("TRADING_KILL_SWITCH", None)
                    if ALERTS_KILL_SWITCH_PATH.exists():
                        ALERTS_KILL_SWITCH_PATH.unlink()
                    st.success("Kill switch cleared in paper mode.")
                    st.rerun()
                if kill_reason:
                    st.caption(kill_reason[:80])
            else:
                if st.button("Trip Kill Switch", key="btn_trip_kill_switch", width="stretch"):
                    trip_kill_switch("Manual operator halt from Chart Desk UI")
                    st.warning("TRADING_KILL_SWITCH tripped.")
                    st.rerun()


def _render_provider_router_health(cfg: Dict[str, Any]) -> None:
    """Render AI Provider Router Health panel with priority reorder saved to config."""
    router = get_llm_router()
    configured_priority = list(cfg.get("provider_priority") or router.provider_priority)
    router.set_provider_priority(configured_priority)
    health = get_provider_health()

    with st.expander("🤖 AI Provider Router Health & Failover Controls", expanded=False):
        active = health.get("active_provider") or "None (awaiting first call)"
        st.caption(f"**Active Provider:** `{active}` | **Current Order:** `{' → '.join(health.get('provider_priority', []))}`")

        providers_map = health.get("providers") or {}
        rows = []
        for prov in health.get("provider_priority", []):
            info = providers_map.get(prov, {})
            if not info.get("configured"):
                badge = "⚪ Unconfigured"
            elif info.get("in_cooldown"):
                badge = f"🟡 Cooldown ({info.get('cooldown_remaining_seconds', 0):.0f}s)"
            else:
                badge = "🟢 Ready"
            rows.append(
                {
                    "Provider": prov,
                    "Status": badge,
                    "Calls": info.get("calls", 0),
                    "Successes": info.get("successes", 0),
                    "Failures": info.get("failures", 0),
                    "Last Model": info.get("last_model") or "—",
                    "Last Error": (info.get("last_error") or "—")[:80],
                }
            )
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)

        st.markdown("**Manual Provider Priority Order**")
        new_order = st.multiselect(
            "Select providers in desired priority order (left to right)",
            options=["nvidia", "gemini", "openrouter", "openai", "custom_openai"],
            default=[p for p in configured_priority if p in {"nvidia", "gemini", "openrouter", "openai", "custom_openai"}],
            key="chart_desk_provider_priority_edit",
        )
        if st.button("Save Provider Priority", key="btn_save_provider_priority", width="content"):
            if new_order:
                cfg["provider_priority"] = list(new_order)
                save_chart_desk_config(cfg)
                router.set_provider_priority(new_order)
                st.success(f"Saved provider priority: {' → '.join(new_order)}")
                st.rerun()
            else:
                st.warning("Select at least one provider.")

        failovers = health.get("failover_history") or []
        if failovers:
            st.markdown("**Recent Failovers**")
            st.dataframe(pd.DataFrame(failovers[-10:]), width="stretch", hide_index=True)


def render_chart_desk_tab(
    render_tab_info_guide: Optional[Callable] = None,
    escape_dollars_fn: Optional[Callable[[str], str]] = None,
) -> None:
    """Render the Dual Charting UI: Live Paper-Trading Desk + Forecast & Diagnostics Panel."""
    esc = escape_dollars_fn or _default_escape_dollars
    cfg = load_chart_desk_config()
    paper_engine = PaperTradingEngine()
    storage_read = get_storage(strict_cloud=False)

    col_head, col_info = st.columns([4.2, 1.3])
    with col_head:
        st.markdown('<div class="header-style">Chart Engine & Paper-Trading Desk</div>', unsafe_allow_html=True)
        st.markdown(
            '<div class="meridian-intro">Hybrid programmatic + Vision-LLM chart desk for US Equities & ETFs with TradingView Lightweight Charts v5, probabilistic forecast cones, and fail-closed paper bracket execution.</div>',
            unsafe_allow_html=True,
        )
    with col_info:
        if render_tab_info_guide:
            render_tab_info_guide(
                title="Chart Engine & Paper-Trading Desk",
                purpose="Combine deterministic technical structure, probabilistic forecast cones, and Vision-LLM chart review with strict paper-only risk guardrails.",
                capabilities=[
                    "TradingView Lightweight Charts v5 candlesticks with EMAs, S/R zones, and Entry/SL/TP levels",
                    "Custom per-ticker timeframe, lookback, and higher-TF trend filter saved to chart_desk_config.json",
                    "Semi-Auto Pending Trade Ticket with operator Approve / Reject + Per-Ticker Auto-Paper Toggle",
                    "Probabilistic forecast cone (p10-p90), Vision-LLM critique, and historical chart_analyses accuracy",
                ],
                use_case="Analyze US equity/ETF setups across intraday or swing timeframes and stage paper bracket orders.",
                methodology="Programmatic EMA/VWAP/ATR/S-R + bootstrapped quantile forecast + Vision-LLM failover router.",
            )

    current_analysis: Optional[ChartAnalysisResult] = st.session_state.get("chart_desk_last_analysis")
    _render_risk_and_freshness_banner(
        paper_engine=paper_engine,
        freshness=current_analysis.freshness if current_analysis else st.session_state.get("chart_desk_last_freshness"),
    )

    # --- Ticker Selector & Per-Ticker Controls ---
    wl_tickers = load_dynamic_watchlist_tickers()
    c_sel, c_custom, c_auto, c_vision, c_btn = st.columns([1.4, 1.3, 1.1, 1.0, 1.3])
    with c_sel:
        picked_wl = st.selectbox(
            "Watchlist US Equity / ETF",
            options=wl_tickers,
            index=0,
            key="chart_desk_wl_ticker",
        )
    with c_custom:
        custom_input = st.text_input(
            "Or Custom US Ticker",
            value="",
            placeholder="e.g. BRK.B, QQQ, NVDA",
            key="chart_desk_custom_ticker",
        ).strip()

    raw_ticker = custom_input if custom_input else picked_wl
    try:
        selected_ticker = normalize_us_equity_ticker(raw_ticker, target="yfinance")
    except UnsupportedAssetError as exc:
        st.error(f"Unsupported symbol: {exc}")
        return

    eff_tf = get_effective_ticker_timeframe(selected_ticker, config=cfg)

    with c_auto:
        auto_cur = bool(eff_tf.get("auto_paper_enabled", False))
        auto_new = st.toggle(
            "Auto-Paper",
            value=auto_cur,
            key=f"auto_paper_toggle_{selected_ticker}",
            help="When enabled, validated setups auto-submit paper bracket orders; otherwise staged as PENDING_APPROVAL.",
        )
        if auto_new != auto_cur:
            cfg.setdefault("auto_paper_enabled", {})[selected_ticker] = bool(auto_new)
            save_chart_desk_config(cfg)
            st.toast(f"Auto-Paper for {selected_ticker} set to {auto_new}.")
            st.rerun()

    with c_vision:
        enable_vision = st.checkbox("Vision-LLM", value=True, key="chart_desk_enable_vision")

    with c_btn:
        st.markdown("<div style='height: 1.65rem;'></div>", unsafe_allow_html=True)
        run_analyze = st.button("🔍 Analyze Chart Now", type="primary", width="stretch", key="btn_analyze_chart_now")

    # --- Custom Timeframe & Lookback Editor ---
    with st.expander(
        f"⏱️ Custom Timeframe & Lookback ({selected_ticker}: {eff_tf['execution_tf']} | Trend {eff_tf['trend_tf']} | {eff_tf['lookback']})",
        expanded=False,
    ):
        tf_c1, tf_c2, tf_c3, tf_c4, tf_c5 = st.columns([1.0, 1.0, 1.0, 1.1, 1.1])
        with tf_c1:
            edit_exec_tf = st.selectbox(
                "Interval",
                options=list(VALID_INTERVALS),
                index=list(VALID_INTERVALS).index(eff_tf["execution_tf"])
                if eff_tf["execution_tf"] in VALID_INTERVALS
                else 4,
                key=f"tf_exec_{selected_ticker}",
            )
        with tf_c2:
            edit_trend_tf = st.selectbox(
                "Higher-TF Trend Filter",
                options=list(VALID_INTERVALS),
                index=list(VALID_INTERVALS).index(eff_tf["trend_tf"])
                if eff_tf["trend_tf"] in VALID_INTERVALS
                else 6,
                key=f"tf_trend_{selected_ticker}",
            )
        with tf_c3:
            edit_lookback = st.selectbox(
                "Lookback",
                options=list(VALID_LOOKBACKS),
                index=list(VALID_LOOKBACKS).index(eff_tf["lookback"])
                if eff_tf["lookback"] in VALID_LOOKBACKS
                else 3,
                key=f"tf_lb_{selected_ticker}",
            )
        with tf_c4:
            edit_start = st.text_input(
                "Start Date (optional)",
                value=str(eff_tf.get("start_date") or ""),
                placeholder="YYYY-MM-DD",
                key=f"tf_start_{selected_ticker}",
            ).strip() or None
        with tf_c5:
            edit_end = st.text_input(
                "End Date (optional)",
                value=str(eff_tf.get("end_date") or ""),
                placeholder="YYYY-MM-DD",
                key=f"tf_end_{selected_ticker}",
            ).strip() or None

        if st.button("💾 Save Timeframe & Lookback to Config", key=f"btn_save_tf_{selected_ticker}", width="content"):
            cfg.setdefault("ticker_overrides", {})[selected_ticker] = {
                "execution_tf": edit_exec_tf,
                "trend_tf": edit_trend_tf,
                "lookback": edit_lookback,
                "start_date": edit_start,
                "end_date": edit_end,
            }
            save_chart_desk_config(cfg)
            st.success(f"Saved custom timeframe override for {selected_ticker} to config/chart_desk_config.json.")
            st.rerun()

    # --- Execute Analysis on Button Click ---
    if run_analyze:
        with st.spinner(f"Fetching {selected_ticker} ({eff_tf['execution_tf']}) & running Hybrid Chart Engine..."):
            try:
                CHART_SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
                snap_path = CHART_SNAPSHOT_DIR / f"{selected_ticker}_{eff_tf['execution_tf']}.png"
                feed_res = fetch_us_equity_bars(
                    ticker=selected_ticker,
                    interval=eff_tf["execution_tf"],
                    lookback=eff_tf["lookback"],
                    start_date=eff_tf.get("start_date"),
                    end_date=eff_tf.get("end_date"),
                    check_freshness=True,
                    max_age_seconds=int(cfg.get("rth_max_age_seconds", 180)),
                )
                bars_df = feed_res["bars"]
                analysis_res = analyze_ticker_chart(
                    ticker=selected_ticker,
                    interval=eff_tf["execution_tf"],
                    lookback=eff_tf["lookback"],
                    start_date=eff_tf.get("start_date"),
                    end_date=eff_tf.get("end_date"),
                    enable_vision=enable_vision,
                    chart_output_path=snap_path,
                    bars_df=bars_df,
                    freshness=feed_res.get("freshness"),
                )
                outcome = process_chart_analysis(
                    analysis_res,
                    paper_engine=paper_engine,
                    lookback=eff_tf["lookback"],
                    strict_cloud=True,
                    config=cfg,
                )
                st.session_state["chart_desk_last_bars"] = bars_df
                st.session_state["chart_desk_last_analysis"] = analysis_res
                st.session_state["chart_desk_last_freshness"] = analysis_res.freshness
                st.session_state["chart_desk_last_outcome"] = outcome
                st.session_state["chart_desk_last_ticker"] = selected_ticker
                current_analysis = analysis_res
                if outcome.get("ok"):
                    st.success(f"{selected_ticker} analysis complete: {outcome.get('status')}")
                else:
                    st.warning(f"{selected_ticker} analysis logged; trade gate status: {outcome.get('status')} ({outcome.get('reason')})")
            except Exception as exc:
                st.error(f"Chart analysis failed for {selected_ticker}: {exc}")

    # Load bars for chart rendering if not yet in session state for this ticker
    bars_df = st.session_state.get("chart_desk_last_bars")
    if bars_df is None or st.session_state.get("chart_desk_last_ticker") != selected_ticker:
        try:
            quick_feed = fetch_us_equity_bars(
                ticker=selected_ticker,
                interval=eff_tf["execution_tf"],
                lookback=eff_tf["lookback"],
                start_date=eff_tf.get("start_date"),
                end_date=eff_tf.get("end_date"),
                check_freshness=True,
                max_age_seconds=int(cfg.get("rth_max_age_seconds", 180)),
            )
            bars_df = quick_feed["bars"]
            st.session_state["chart_desk_last_bars"] = bars_df
            st.session_state["chart_desk_last_freshness"] = quick_feed["freshness"]
            st.session_state["chart_desk_last_ticker"] = selected_ticker
            if st.session_state.get("chart_desk_last_analysis") and st.session_state["chart_desk_last_analysis"].ticker != selected_ticker:
                current_analysis = None
        except Exception as exc:
            st.warning(f"Unable to load live bars for {selected_ticker}: {exc}")
            bars_df = None

    pending_rows = storage_read.fetch_pending_setups(status="PENDING_APPROVAL", limit=20)
    active_setup_for_chart = next(
        (r for r in pending_rows if r.get("symbol") == selected_ticker),
        (st.session_state.get("chart_desk_last_outcome") or {}).get("setup"),
    )

    # =========================================================================
    # PANEL 1: LIVE PAPER-TRADING DESK (TradingView Lightweight Charts v5)
    # =========================================================================
    st.markdown("### 📈 Live Paper-Trading Desk")
    desk_col, ticket_col = st.columns([2.3, 1.1])

    with desk_col:
        if bars_df is not None and not bars_df.empty:
            rendered_lwc = False
            if HAS_LIGHTWEIGHT_CHARTS and lightweight_charts_v5_component is not None:
                try:
                    lwc_charts = build_lightweight_charts_payload(
                        bars_df,
                        analysis=current_analysis if (current_analysis and current_analysis.ticker == selected_ticker) else None,
                        active_setup=active_setup_for_chart,
                        interval=eff_tf["execution_tf"],
                    )
                    lightweight_charts_v5_component(
                        name=f"{selected_ticker} ({eff_tf['execution_tf']})",
                        charts=lwc_charts,
                        height=480,
                        key=f"lwc_chart_{selected_ticker}_{eff_tf['execution_tf']}",
                    )
                    rendered_lwc = True
                    st.caption("TradingView Lightweight Charts v5 · EMA 9/21/50/200 · S/R Zones · Active Entry/SL/TP")
                except Exception as lwc_exc:
                    st.caption(f"Lightweight Charts fallback triggered ({lwc_exc}); rendering Plotly candlesticks.")

            if not rendered_lwc:
                fallback_fig = build_plotly_candlestick_fallback(
                    bars_df,
                    ticker=selected_ticker,
                    interval=eff_tf["execution_tf"],
                    analysis=current_analysis if (current_analysis and current_analysis.ticker == selected_ticker) else None,
                    active_setup=active_setup_for_chart,
                )
                st.plotly_chart(fallback_fig, width="stretch")
        else:
            st.info("Select a valid US Equity/ETF ticker to load candlestick bars.")

    with ticket_col:
        st.markdown("#### 🎫 Semi-Auto Pending Trade Ticket")
        if not pending_rows:
            st.info("No `PENDING_APPROVAL` trade setups queued. Click **Analyze Chart Now** to evaluate a setup.")
        else:
            for row in pending_rows[:5]:
                sid = int(row["id"])
                strat_label = STRATEGY_NAMES.get(row.get("strategy_id", ""), row.get("strategy_id", ""))
                with st.container(border=True):
                    st.markdown(f"**#{sid} · {row['symbol']} ({row['timeframe']}) · `{row['side']}`**")
                    st.caption(f"Strategy: {strat_label} | Qty: **{int(row['qty'])}** shares")
                    st.markdown(
                        f"Entry: `${float(row['entry']):.2f}` · SL: `${float(row['stop_loss']):.2f}` · TP: `${float(row['take_profit']):.2f}`"
                    )
                    b_app, b_rej = st.columns(2)
                    with b_app:
                        if st.button("Approve (Submit Paper Order)", key=f"btn_approve_setup_{sid}", type="primary", width="stretch"):
                            res = approve_pending_setup(
                                sid,
                                paper_engine=paper_engine,
                                freshness=st.session_state.get("chart_desk_last_freshness"),
                                strict_cloud=True,
                            )
                            if res.get("ok"):
                                st.success(f"Paper order executed: {res.get('client_order_id')}")
                                st.rerun()
                            else:
                                st.error(f"Blocked: {res.get('reason')}")
                    with b_rej:
                        if st.button("Reject", key=f"btn_reject_setup_{sid}", width="stretch"):
                            res = reject_pending_setup(sid, strict_cloud=False)
                            if res.get("ok"):
                                st.info(f"Setup #{sid} rejected.")
                                st.rerun()
                            else:
                                st.error(res.get("reason"))

    # =========================================================================
    # PANEL 2: FORECAST & DIAGNOSTICS PANEL (Plotly)
    # =========================================================================
    st.markdown("### 🔮 Forecast & Diagnostics Panel")
    if current_analysis is not None and current_analysis.ticker == selected_ticker:
        fc_col, vis_col = st.columns([1.45, 1.0])
        with fc_col:
            cone_fig = build_plotly_forecast_cone(current_analysis)
            st.plotly_chart(cone_fig, width="stretch")

            st.markdown("**Detected Chart & Candlestick Patterns**")
            if current_analysis.patterns:
                pat_rows = [
                    {
                        "Pattern": p.name,
                        "Direction": p.direction,
                        "Confidence": f"{p.confidence * 100:.0f}%",
                        "Description": p.description,
                    }
                    for p in current_analysis.patterns
                ]
                st.dataframe(pd.DataFrame(pat_rows), width="stretch", hide_index=True)
            else:
                st.caption("No discrete patterns triggered on the latest bar window.")

        with vis_col:
            vr = current_analysis.vision_review
            with st.container(border=True):
                st.markdown("**Vision-LLM Structured Critique**")
                st.markdown(
                    f"- **Merged Bias:** `{current_analysis.merged_bias.upper()}` ({current_analysis.merged_confidence_0_to_100:.1f}%)\n"
                    f"- **Regime:** `{current_analysis.regime}`\n"
                    f"- **Provider / Model:** `{vr.provider_used}` / `{vr.model_used or 'deterministic'}`\n"
                    f"- **Fallback Mode:** `{'Quant-Only Fallback' if vr.quant_only_fallback else 'Vision-LLM Active'}`\n"
                    f"- **Recommended Strategy:** `{vr.recommended_strategy}`"
                )
                if vr.rationale:
                    st.caption(esc(vr.rationale))

            if current_analysis.chart_png_path and Path(current_analysis.chart_png_path).exists():
                st.markdown("**Rendered Chart Snapshot (Vision Input)**")
                st.image(current_analysis.chart_png_path, width="stretch")
    else:
        st.info("Run **Analyze Chart Now** to view the probabilistic forecast cone, detected patterns, and Vision-LLM critique.")

    # --- Historical Accuracy Table (from chart_analyses) ---
    st.markdown("#### 📊 Historical Accuracy (`chart_analyses`)")
    hist_rows = storage_read.fetch_chart_analyses(ticker=selected_ticker, limit=50)
    if hist_rows:
        evaluated = [r for r in hist_rows if r.get("direction_hit") is not None]
        hits = sum(1 for r in evaluated if bool(r.get("direction_hit")))
        hit_rate = (hits / len(evaluated) * 100.0) if evaluated else None
        st.caption(
            f"Records for **{selected_ticker}**: {len(hist_rows)} | Evaluated: {len(evaluated)} | "
            f"Direction Hit Rate: {f'{hit_rate:.1f}%' if hit_rate is not None else 'Pending Horizon'}"
        )
        display_hist = [
            {
                "Created At": r.get("created_at"),
                "Ticker": r.get("ticker"),
                "Timeframe": r.get("timeframe"),
                "Regime": r.get("regime"),
                "Strategy": r.get("strategy_selected"),
                "Provider": r.get("provider_used"),
                "Realized Price": r.get("realized_price_horizon"),
                "Direction Hit": r.get("direction_hit"),
            }
            for r in hist_rows[:25]
        ]
        st.dataframe(pd.DataFrame(display_hist), width="stretch", hide_index=True)
    else:
        st.caption(f"No historical `chart_analyses` records stored yet for {selected_ticker}.")

    # --- AI Provider Router Health ---
    _render_provider_router_health(cfg)
