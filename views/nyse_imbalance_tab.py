"""
views/nyse_imbalance_tab.py - NYSE Opening & Closing Auction Order Imbalance Tracker
Institutional Streamlit workstation tab for monitoring NYSE Pillar / NOI auction
imbalances, intraday liquidity absorption & side flips, and deterministic
NYSE Rule 7.35P clearing-price simulation with collar clamping.
"""

from __future__ import annotations

import html
import json
from typing import Any, Callable, Dict, List, Optional, Sequence

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from tools.nyse_imbalance import (
    AUCTION_TYPES,
    ORDER_TYPES,
    AuctionImbalanceSnapshot,
    AuctionOrder,
    ClearingPriceResult,
    NYSEImbalanceService,
    compute_auction_clearing_price,
)
from tools.ui_components import render_stat_card

IMBALANCE_DF_COLUMNS: List[str] = [
    "Symbol",
    "Sector",
    "Side",
    "Imbalance Shares",
    "Imbalance $",
    "Paired Shares",
    "Paired $",
    "Ref Price",
    "Clearing Price",
    "Dislocation bps",
    "Buy Pressure %",
    "Collar Risk",
    "Source",
]

MODE_LIVE_LABEL = "Live / Uploaded Feed (Zero Fabrication)"
MODE_SIM_LABEL = "Synthetic Auction Replay (SIM)"

_COLOR_BUY = "#34D399"
_COLOR_SELL = "#F87171"
_COLOR_PAIRED = "#60A5FA"
_COLOR_AMBER = "#FBBF24"
_COLOR_MUTED = "#8C94A4"
_COLOR_TEXT = "#EAECEF"
_COLOR_GRID = "#242830"
_COLOR_BG = "#111419"
_COLOR_PANEL = "#16191F"


# ---------------------------------------------------------------------------
# Pure Testable Helpers
# ---------------------------------------------------------------------------

def _fmt_usd_compact(value: float) -> str:
    sign = "-" if value < 0 else ""
    abs_val = abs(float(value))
    if abs_val >= 1e9:
        return f"{sign}${abs_val / 1e9:,.2f}B"
    if abs_val >= 1e6:
        return f"{sign}${abs_val / 1e6:,.2f}M"
    if abs_val >= 1e3:
        return f"{sign}${abs_val / 1e3:,.1f}K"
    return f"{sign}${abs_val:,.2f}"


def _fmt_countdown(seconds: int) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def build_imbalance_dataframe(snapshots: Sequence[Any]) -> pd.DataFrame:
    """Convert snapshot dicts or `AuctionImbalanceSnapshot` objects into a display DataFrame."""
    if not snapshots:
        return pd.DataFrame(columns=IMBALANCE_DF_COLUMNS)

    rows: List[Dict[str, Any]] = []
    for item in snapshots:
        if isinstance(item, AuctionImbalanceSnapshot):
            rec = item.to_enriched_dict()
        elif isinstance(item, dict):
            rec = item
        else:
            continue

        collar_flag = "HIGH RISK" if bool(rec.get("collar_breach_risk")) else "OK"
        rows.append(
            {
                "Symbol": str(rec.get("symbol", "")),
                "Sector": str(rec.get("sector", "Other")),
                "Side": str(rec.get("imbalance_side", "BALANCED")),
                "Imbalance Shares": int(rec.get("total_imbalance_shares", 0) or 0),
                "Imbalance $": round(float(rec.get("imbalance_notional", 0.0) or 0.0), 2),
                "Paired Shares": int(rec.get("paired_shares", 0) or 0),
                "Paired $": round(float(rec.get("paired_notional", 0.0) or 0.0), 2),
                "Ref Price": round(float(rec.get("reference_price", 0.0) or 0.0), 2),
                "Clearing Price": round(
                    float(rec.get("indicative_match_price", rec.get("clearing_price", 0.0)) or 0.0),
                    2,
                ),
                "Dislocation bps": round(float(rec.get("clearing_dislocation_bps", 0.0) or 0.0), 2),
                "Buy Pressure %": round(float(rec.get("buy_pressure_pct", 50.0) or 50.0), 2),
                "Collar Risk": collar_flag,
                "Source": str(rec.get("data_source", "")),
            }
        )

    return pd.DataFrame(rows, columns=IMBALANCE_DF_COLUMNS)


def generate_sample_pillar_csv() -> str:
    """Return a valid NYSE Pillar CSV template demonstrating the accepted schema."""
    return (
        "symbol,auction_type,imbalance_side,total_imbalance_shares,market_imbalance_shares,"
        "paired_shares,reference_price,indicative_match_price,continuous_book_clearing_price,"
        "closing_only_clearing_price,lower_collar,upper_collar,timestamp_utc,sector,"
        "freeze_status,data_source\n"
        "JPM,CLOSE,BUY,185000,62000,940000,245.50,246.85,246.40,247.00,240.59,250.41,"
        "2026-12-30T20:55:00Z,Financials,FROZEN,template_example\n"
        "WMT,CLOSE,SELL,120000,38000,1150000,92.80,92.35,92.50,92.25,90.94,94.66,"
        "2026-12-30T20:55:00Z,Consumer Staples,FROZEN,template_example\n"
        "IBM,CLOSE,BALANCED,0,0,610000,224.90,224.90,224.90,224.90,220.40,229.40,"
        "2026-12-30T20:55:00Z,Technology,FROZEN,template_example\n"
    )


# ---------------------------------------------------------------------------
# Plotly Chart Builders
# ---------------------------------------------------------------------------

def _apply_dark_layout(fig: go.Figure, title: str, height: int = 400) -> go.Figure:
    fig.update_layout(
        title=dict(text=title, font=dict(color=_COLOR_TEXT, size=14)),
        height=height,
        paper_bgcolor=_COLOR_BG,
        plot_bgcolor=_COLOR_PANEL,
        font=dict(color=_COLOR_TEXT, size=12),
        margin=dict(l=48, r=24, t=48, b=40),
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.02,
            xanchor="right",
            x=1.0,
            font=dict(color=_COLOR_MUTED, size=11),
        ),
        xaxis=dict(gridcolor=_COLOR_GRID, zerolinecolor="#374151"),
        yaxis=dict(gridcolor=_COLOR_GRID, zerolinecolor="#374151"),
    )
    return fig


def _build_diverging_imbalance_chart(snapshots: Sequence[Dict[str, Any]]) -> go.Figure:
    ordered = sorted(
        snapshots,
        key=lambda s: abs(float(s.get("abs_imbalance_notional", s.get("imbalance_notional", 0.0)) or 0.0)),
    )
    symbols = [str(s.get("symbol", "")) for s in ordered]
    values = [float(s.get("imbalance_notional", 0.0) or 0.0) for s in ordered]
    colors = [_COLOR_BUY if v >= 0 else _COLOR_SELL for v in values]
    text_labels = [_fmt_usd_compact(v) for v in values]

    fig = go.Figure(
        data=[
            go.Bar(
                y=symbols,
                x=values,
                orientation="h",
                marker=dict(color=colors),
                text=text_labels,
                textposition="outside",
                hovertemplate="<b>%{y}</b><br>Imbalance Notional: $%{x:,.0f}<extra></extra>",
                name="Signed Imbalance ($)",
            )
        ]
    )
    _apply_dark_layout(
        fig,
        "Buy vs. Sell Pressure Ranked by |Imbalance Notional|",
        height=max(360, 26 * len(ordered) + 120),
    )
    fig.update_layout(
        xaxis=dict(title=dict(text="Signed Imbalance Notional (USD)"), gridcolor=_COLOR_GRID, zeroline=True),
        yaxis=dict(title=dict(text=""), gridcolor=_COLOR_GRID),
        showlegend=False,
    )
    return fig


def _build_sector_imbalance_chart(sector_breakdown: Sequence[Dict[str, Any]]) -> go.Figure:
    sectors = [str(s.get("sector", "Other")) for s in sector_breakdown]
    values = [float(s.get("net_imbalance_notional", 0.0) or 0.0) for s in sector_breakdown]
    colors = [_COLOR_BUY if v >= 0 else _COLOR_SELL for v in values]

    fig = go.Figure(
        data=[
            go.Bar(
                x=sectors,
                y=values,
                marker=dict(color=colors),
                text=[_fmt_usd_compact(v) for v in values],
                textposition="outside",
                hovertemplate="<b>%{x}</b><br>Net Imbalance: $%{y:,.0f}<extra></extra>",
                name="Sector Net Imbalance",
            )
        ]
    )
    _apply_dark_layout(fig, "Sector Net Auction Imbalance (USD)", height=360)
    fig.update_layout(
        xaxis=dict(title=dict(text="Sector"), gridcolor=_COLOR_GRID),
        yaxis=dict(title=dict(text="Net Imbalance (USD)"), gridcolor=_COLOR_GRID, zeroline=True),
        showlegend=False,
    )
    return fig


def _build_trajectory_liquidity_chart(history: Sequence[Dict[str, Any]], symbol: str) -> go.Figure:
    times = [str(h.get("timestamp_et") or h.get("timestamp_utc") or "")[-8:] for h in history]
    paired = [int(h.get("paired_shares", 0) or 0) for h in history]
    signed_imb = [int(h.get("signed_imbalance_shares", 0) or 0) for h in history]
    imb_colors = [_COLOR_BUY if v >= 0 else _COLOR_SELL for v in signed_imb]

    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            x=times,
            y=paired,
            name="Paired Shares",
            marker=dict(color="rgba(96, 165, 250, 0.45)", line=dict(color=_COLOR_PAIRED, width=1)),
            yaxis="y",
            hovertemplate="%{x}<br>Paired: %{y:,} sh<extra></extra>",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=times,
            y=signed_imb,
            name="Signed Imbalance Shares",
            mode="lines+markers",
            line=dict(color=_COLOR_AMBER, width=2),
            marker=dict(color=imb_colors, size=8, line=dict(color=_COLOR_TEXT, width=1)),
            yaxis="y2",
            hovertemplate="%{x}<br>Signed Imbalance: %{y:+,} sh<extra></extra>",
        )
    )
    _apply_dark_layout(fig, f"{symbol} Intraday Paired Liquidity & Imbalance Trajectory", height=380)
    fig.update_layout(
        xaxis=dict(title=dict(text="Time (ET)"), gridcolor=_COLOR_GRID),
        yaxis=dict(title=dict(text="Paired Shares"), gridcolor=_COLOR_GRID),
        yaxis2=dict(
            title=dict(text="Signed Imbalance Shares"),
            overlaying="y",
            side="right",
            showgrid=False,
            zeroline=True,
            zerolinecolor="#6B7280",
        ),
    )
    return fig


def _build_trajectory_price_chart(history: Sequence[Dict[str, Any]], symbol: str) -> go.Figure:
    times = [str(h.get("timestamp_et") or h.get("timestamp_utc") or "")[-8:] for h in history]
    clearing = [float(h.get("indicative_match_price", 0.0) or 0.0) for h in history]
    ref_prices = [float(h.get("reference_price", 0.0) or 0.0) for h in history]
    upper_collars = [h.get("upper_collar") for h in history]
    lower_collars = [h.get("lower_collar") for h in history]

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=times,
            y=clearing,
            name="Indicative Clearing Price",
            mode="lines+markers",
            line=dict(color=_COLOR_BUY, width=2.5),
            hovertemplate="%{x}<br>Clearing: $%{y:,.2f}<extra></extra>",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=times,
            y=ref_prices,
            name="Reference Price",
            mode="lines",
            line=dict(color=_COLOR_PAIRED, width=1.8, dash="dash"),
            hovertemplate="%{x}<br>Ref: $%{y:,.2f}<extra></extra>",
        )
    )
    if any(v is not None for v in upper_collars):
        fig.add_trace(
            go.Scatter(
                x=times,
                y=upper_collars,
                name="Upper Collar",
                mode="lines",
                line=dict(color=_COLOR_SELL, width=1.4, dash="dot"),
                hovertemplate="%{x}<br>Upper Collar: $%{y:,.2f}<extra></extra>",
            )
        )
    if any(v is not None for v in lower_collars):
        fig.add_trace(
            go.Scatter(
                x=times,
                y=lower_collars,
                name="Lower Collar",
                mode="lines",
                line=dict(color=_COLOR_AMBER, width=1.4, dash="dot"),
                hovertemplate="%{x}<br>Lower Collar: $%{y:,.2f}<extra></extra>",
            )
        )

    _apply_dark_layout(fig, f"{symbol} Indicative Clearing Price vs. Reference & Collars", height=380)
    fig.update_layout(
        xaxis=dict(title=dict(text="Time (ET)"), gridcolor=_COLOR_GRID),
        yaxis=dict(title=dict(text="Price (USD)"), gridcolor=_COLOR_GRID),
    )
    return fig


def _build_clearing_ladder_chart(result: ClearingPriceResult) -> go.Figure:
    prices = [lvl.price for lvl in result.price_ladder]
    cum_buy = [lvl.cum_buy_shares for lvl in result.price_ladder]
    cum_sell = [lvl.cum_sell_shares for lvl in result.price_ladder]
    paired = [lvl.paired_shares for lvl in result.price_ladder]

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=prices,
            y=cum_buy,
            name="Cumulative Buy Shares",
            mode="lines+markers",
            line=dict(color=_COLOR_BUY, width=2.5),
            hovertemplate="$%{x:,.2f}<br>Cum Buy: %{y:,}<extra></extra>",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=prices,
            y=cum_sell,
            name="Cumulative Sell Shares",
            mode="lines+markers",
            line=dict(color=_COLOR_SELL, width=2.5),
            hovertemplate="$%{x:,.2f}<br>Cum Sell: %{y:,}<extra></extra>",
        )
    )
    fig.add_trace(
        go.Bar(
            x=prices,
            y=paired,
            name="Paired Shares at Price",
            marker=dict(color="rgba(96, 165, 250, 0.35)"),
            hovertemplate="$%{x:,.2f}<br>Paired: %{y:,}<extra></extra>",
        )
    )

    fig.add_vline(
        x=result.clearing_price,
        line_width=2,
        line_color=_COLOR_AMBER,
        annotation_text=f"Clear ${result.clearing_price:,.2f}",
        annotation_position="top",
    )
    fig.add_vline(
        x=result.reference_price,
        line_width=1.5,
        line_dash="dash",
        line_color=_COLOR_PAIRED,
        annotation_text=f"Ref ${result.reference_price:,.2f}",
        annotation_position="bottom",
    )
    if result.lower_collar is not None:
        fig.add_vline(
            x=result.lower_collar,
            line_width=1.2,
            line_dash="dot",
            line_color=_COLOR_MUTED,
            annotation_text="L-Collar",
            annotation_position="bottom left",
        )
    if result.upper_collar is not None:
        fig.add_vline(
            x=result.upper_collar,
            line_width=1.2,
            line_dash="dot",
            line_color=_COLOR_MUTED,
            annotation_text="U-Collar",
            annotation_position="bottom right",
        )

    _apply_dark_layout(fig, "NYSE Rule 7.35P Cumulative Buy vs. Sell Price Ladder", height=400)
    fig.update_layout(
        xaxis=dict(title=dict(text="Candidate Price (USD)"), gridcolor=_COLOR_GRID),
        yaxis=dict(title=dict(text="Shares"), gridcolor=_COLOR_GRID),
        barmode="overlay",
    )
    return fig


# ---------------------------------------------------------------------------
# Sub-tab Renderers
# ---------------------------------------------------------------------------

def _render_clock_bar(clock: Dict[str, Any]) -> None:
    et_time = html.escape(str(clock.get("timestamp_et", "N/A")))
    phase = html.escape(str(clock.get("phase", "UNKNOWN")))
    freeze_active = bool(clock.get("moc_freeze_active", False))
    freeze_text = "MOC FREEZE ACTIVE" if freeze_active else "ACCEPTING MOC/LOC"
    freeze_color = _COLOR_SELL if freeze_active else _COLOR_BUY
    countdown = html.escape(_fmt_countdown(int(clock.get("seconds_to_next_auction", 0) or 0)))
    next_et = html.escape(str(clock.get("next_auction_time_et", "")))

    st.markdown(
        f"""
        <div style="background:#16191F; border:1px solid #242830; border-radius:8px; padding:0.70rem 1.0rem;
                    display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; margin-bottom:0.75rem;">
            <div>
                <span style="font-size:0.72rem; color:#8C94A4; text-transform:uppercase;">NYSE Clock (ET)</span><br/>
                <span style="font-size:0.95rem; font-weight:600; color:#EAECEF; font-variant-numeric:tabular-nums;">{et_time}</span>
            </div>
            <div>
                <span style="font-size:0.72rem; color:#8C94A4; text-transform:uppercase;">Auction Phase</span><br/>
                <span style="font-size:0.92rem; font-weight:600; color:#60A5FA;">{phase}</span>
            </div>
            <div>
                <span style="font-size:0.72rem; color:#8C94A4; text-transform:uppercase;">MOC Freeze Status</span><br/>
                <span style="font-size:0.92rem; font-weight:600; color:{freeze_color};">{freeze_text}</span>
            </div>
            <div>
                <span style="font-size:0.72rem; color:#8C94A4; text-transform:uppercase;">Next Cross Countdown</span><br/>
                <span style="font-size:0.95rem; font-weight:600; color:#FBBF24; font-variant-numeric:tabular-nums;">{countdown}</span>
                <span style="font-size:0.72rem; color:#7E8694; margin-left:6px;">({next_et} ET)</span>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _render_simulator_and_upload_tab(service: NYSEImbalanceService) -> None:
    st.markdown("#### Deterministic NYSE Rule 7.35P Clearing Price Simulator")
    st.caption(
        "Hierarchy: (1) Maximize paired shares → (2) Minimize residual imbalance → "
        "(3) Minimize distance to Reference Price → Clamp to [Lower Collar, Upper Collar] if breached."
    )

    p1, p2, p3 = st.columns(3)
    with p1:
        ref_price = st.number_input("Reference Price ($)", min_value=0.01, value=100.00, step=0.25, key="nyse_sim_ref")
    with p2:
        use_lower = st.checkbox("Lower Collar", value=True, key="nyse_sim_use_lc")
        lower_collar = (
            st.number_input("Lower Collar ($)", min_value=0.01, value=98.00, step=0.25, key="nyse_sim_lc")
            if use_lower
            else None
        )
    with p3:
        use_upper = st.checkbox("Upper Collar", value=True, key="nyse_sim_use_uc")
        upper_collar = (
            st.number_input("Upper Collar ($)", min_value=0.01, value=102.00, step=0.25, key="nyse_sim_uc")
            if use_upper
            else None
        )

    default_orders_df = pd.DataFrame(
        [
            {"side": "BUY", "order_type": "MOC", "quantity": 120000, "limit_price": None},
            {"side": "BUY", "order_type": "LOC", "quantity": 100000, "limit_price": 100.50},
            {"side": "BUY", "order_type": "DQUOTE", "quantity": 80000, "limit_price": 101.00},
            {"side": "SELL", "order_type": "MOC", "quantity": 95000, "limit_price": None},
            {"side": "SELL", "order_type": "LOC", "quantity": 110000, "limit_price": 99.75},
            {"side": "SELL", "order_type": "LOC", "quantity": 95000, "limit_price": 100.25},
        ]
    )

    edited_df = st.data_editor(
        default_orders_df,
        num_rows="dynamic",
        width="stretch",
        key="nyse_order_book_editor",
        column_config={
            "side": st.column_config.SelectboxColumn("Side", options=["BUY", "SELL"], required=True),
            "order_type": st.column_config.SelectboxColumn("Order Type", options=list(ORDER_TYPES), required=True),
            "quantity": st.column_config.NumberColumn("Quantity (sh)", min_value=1, step=1000, required=True),
            "limit_price": st.column_config.NumberColumn("Limit Price ($)", min_value=0.01, step=0.05, format="%.2f"),
        },
    )

    parsed_orders: List[AuctionOrder] = []
    order_errors: List[str] = []
    for idx, row in edited_df.iterrows():
        raw_qty = row.get("quantity")
        if raw_qty is None or pd.isna(raw_qty) or int(raw_qty) <= 0:
            continue
        otype = str(row.get("order_type") or "LOC").strip().upper()
        raw_lp = row.get("limit_price")
        lp = None if (raw_lp is None or pd.isna(raw_lp) or otype in ("MOC", "MOO")) else float(raw_lp)
        try:
            parsed_orders.append(
                AuctionOrder(
                    side=str(row.get("side") or "BUY"),
                    order_type=otype,
                    quantity=int(raw_qty),
                    limit_price=lp,
                )
            )
        except Exception as exc:
            order_errors.append(f"Row {idx}: {exc}")

    for err in order_errors:
        st.warning(err)

    if parsed_orders:
        try:
            res = compute_auction_clearing_price(
                orders=parsed_orders,
                reference_price=float(ref_price),
                lower_collar=float(lower_collar) if lower_collar is not None else None,
                upper_collar=float(upper_collar) if upper_collar is not None else None,
            )
            c1, c2, c3, c4, c5 = st.columns(5)
            with c1:
                st.metric("Clearing Price", f"${res.clearing_price:,.2f}")
            with c2:
                st.metric("Paired Shares", f"{res.paired_shares:,}")
            with c3:
                st.metric("Residual Imbalance", f"{res.imbalance_shares:,} ({res.imbalance_side})")
            with c4:
                st.metric("Dislocation", f"{res.dislocation_bps:+.1f} bps")
            with c5:
                st.metric("Collar Status", "CLAMPED" if res.collar_clamped else "WITHIN COLLAR")

            if res.collar_clamped:
                st.warning(
                    f"Collar clamping triggered — indicative clearing price was clamped to "
                    f"${res.clearing_price:,.2f}."
                )

            st.plotly_chart(_build_clearing_ladder_chart(res), width="stretch", key="nyse_ladder_chart")
            ladder_df = pd.DataFrame([lvl.model_dump() for lvl in res.price_ladder])
            st.dataframe(ladder_df, width="stretch", hide_index=True)
        except Exception as exc:
            st.error(f"Clearing price calculation error: {exc}")
    else:
        st.info("Add at least one valid order row above to compute the Rule 7.35P clearing price.")

    st.divider()
    st.markdown("#### Upload / Paste NYSE Pillar Imbalance Feed (Live SQLite Store)")
    st.caption(
        "Ingests CSV, TSV, pipe-delimited, or JSON rows into `data/nyse_imbalance.db` with `is_synthetic=False`. "
        "Download the template CSV below for accepted column names."
    )

    sample_csv = generate_sample_pillar_csv()
    st.download_button(
        label="Download Sample NYSE Pillar CSV Template",
        data=sample_csv,
        file_name="nyse_pillar_imbalance_template.csv",
        mime="text/csv",
        key="nyse_download_template_subtab",
    )

    uploaded = st.file_uploader(
        "Upload NYSE Pillar CSV / TSV / JSON file",
        type=["csv", "tsv", "txt", "json"],
        key="nyse_feed_uploader",
    )
    paste_text = st.text_area(
        "Or paste raw CSV / JSON rows",
        height=130,
        placeholder="symbol,auction_type,imbalance_side,total_imbalance_shares,paired_shares,reference_price,indicative_match_price",
        key="nyse_feed_paste",
    )

    if st.button("Ingest Feed into Live Store", key="nyse_ingest_btn", type="primary"):
        payload_text = ""
        is_json = False
        source_label = "user_upload"

        if uploaded is not None:
            payload_text = uploaded.getvalue().decode("utf-8", errors="replace")
            is_json = uploaded.name.lower().endswith(".json")
            source_label = f"upload:{uploaded.name}"
        elif paste_text.strip():
            payload_text = paste_text.strip()
            is_json = payload_text.startswith("[") or payload_text.startswith("{")
            source_label = "user_paste"

        if not payload_text.strip():
            st.warning("Please upload a file or paste CSV/JSON rows first.")
        else:
            try:
                if is_json:
                    parsed_json = json.loads(payload_text)
                    rows = parsed_json if isinstance(parsed_json, list) else parsed_json.get("snapshots", [parsed_json])
                    report = service.ingest_rows(rows, default_source=source_label)
                else:
                    report = service.ingest_csv(payload_text, default_source=source_label)

                st.success(
                    f"Ingested {report['ingested_count']} snapshot(s) for "
                    f"{', '.join(report['symbols']) or 'no symbols'}."
                )
                for w in report.get("warnings", []):
                    st.warning(w)
                if report["ingested_count"] > 0:
                    st.rerun()
            except Exception as exc:
                st.error(f"Feed ingestion failed: {exc}")


# ---------------------------------------------------------------------------
# Main Tab Entrypoint
# ---------------------------------------------------------------------------

def render_nyse_imbalance_tab(
    render_tab_info_guide: Optional[Callable[..., Any]] = None,
) -> None:
    """Render the NYSE Opening & Closing Auction Order Imbalance Tracker workstation tab."""
    st.markdown("## NYSE Order Imbalance Tracker")
    if callable(render_tab_info_guide):
        try:
            render_tab_info_guide(
                "NYSE Auction Imbalance (Rule 7.35P)",
                "Tracks NYSE opening & closing auction paired liquidity, net buy/sell pressure, "
                "clearing price dislocation, collar utilization, and Rule 7.35P indicative crosses.",
            )
        except Exception:
            pass

    service = NYSEImbalanceService()

    ctrl1, ctrl2, ctrl3 = st.columns([3.0, 1.4, 1.0])
    with ctrl1:
        mode_choice = st.radio(
            "Feed Mode",
            options=[MODE_LIVE_LABEL, MODE_SIM_LABEL],
            horizontal=True,
            key="nyse_feed_mode_radio",
        )
    with ctrl2:
        auction_type = st.selectbox(
            "Auction Type",
            options=list(AUCTION_TYPES),
            index=1,  # Default CLOSE
            key="nyse_auction_type_select",
        )
    with ctrl3:
        limit = st.number_input("Max Tickers", min_value=5, max_value=100, value=25, step=5, key="nyse_limit_input")

    is_sim = mode_choice == MODE_SIM_LABEL
    payload = service.get_snapshot(auction_type=auction_type, sim=is_sim, limit=int(limit))
    clock = payload.get("clock", {})
    summary = payload.get("summary", {})
    snapshots: List[Dict[str, Any]] = payload.get("snapshots", [])

    _render_clock_bar(clock)

    if is_sim:
        st.warning(
            "SYNTHETIC_SIM MODE ACTIVE — All figures, imbalances, trajectories, and clearing prices "
            "displayed below are deterministic simulated auction data for exploration/testing only."
        )
    elif not snapshots:
        st.info(
            "No live NYSE Pillar / NOI imbalance snapshots are loaded in `data/nyse_imbalance.db` yet "
            "(Zero-Fabrication Guard active). Upload or paste an NYSE Pillar CSV/JSON file in the "
            "**Rule 7.35P Clearing Price Simulator & Feed Upload** tab, or switch to "
            "**Synthetic Auction Replay (SIM)** for exploration."
        )
        st.download_button(
            label="Download Sample NYSE Pillar CSV Template",
            data=generate_sample_pillar_csv(),
            file_name="nyse_pillar_imbalance_template.csv",
            mime="text/csv",
            key="nyse_download_template_banner",
        )

    # Top KPI row
    net_imb = float(summary.get("net_imbalance_notional", 0.0) or 0.0)
    total_paired = float(summary.get("total_paired_notional", 0.0) or 0.0)
    buy_cnt = int(summary.get("buy_count", 0) or 0)
    sell_cnt = int(summary.get("sell_count", 0) or 0)
    buy_pct = float(summary.get("buy_pressure_pct", 50.0) or 50.0)
    avg_disloc = float(summary.get("avg_dislocation_bps", 0.0) or 0.0)
    collar_risk_cnt = int(summary.get("collar_risk_count", 0) or 0)

    k1, k2, k3, k4, k5 = st.columns(5)
    with k1:
        st.markdown(
            render_stat_card(
                "Net Market Imbalance",
                _fmt_usd_compact(net_imb),
                "BUY Skew" if net_imb >= 0 else "SELL Skew",
                is_positive=(net_imb >= 0),
                note=f"Gross {_fmt_usd_compact(float(summary.get('gross_imbalance_notional', 0.0) or 0.0))}",
            ),
            unsafe_allow_html=True,
        )
    with k2:
        st.markdown(
            render_stat_card(
                "Total Paired Notional",
                _fmt_usd_compact(total_paired),
                f"{int(summary.get('total_symbols', 0) or 0)} symbols",
                is_positive=True,
                note=f"Source: {payload.get('data_source', 'live_none')}",
            ),
            unsafe_allow_html=True,
        )
    with k3:
        st.markdown(
            render_stat_card(
                "Buy vs. Sell / Pressure",
                f"{buy_cnt}B / {sell_cnt}S",
                f"{buy_pct:.1f}% Buy",
                is_positive=(buy_pct >= 50.0),
                note=f"{100.0 - buy_pct:.1f}% Sell",
            ),
            unsafe_allow_html=True,
        )
    with k4:
        st.markdown(
            render_stat_card(
                "Avg Clearing Dislocation",
                f"{avg_disloc:+.1f} bps",
                "vs. Reference Price",
                is_positive=(avg_disloc >= 0.0),
            ),
            unsafe_allow_html=True,
        )
    with k5:
        st.markdown(
            render_stat_card(
                "Collar Breach Risk",
                str(collar_risk_cnt),
                "≥85% Utilization" if collar_risk_cnt > 0 else "All Clear",
                is_positive=(collar_risk_cnt == 0),
            ),
            unsafe_allow_html=True,
        )

    st.markdown("<div style='height:0.65rem;'></div>", unsafe_allow_html=True)

    tab_tape, tab_drilldown, tab_sim = st.tabs(
        [
            "Market Imbalance Tape",
            "Ticker Auction Drilldown",
            "Rule 7.35P Clearing Price Simulator & Feed Upload",
        ]
    )

    with tab_tape:
        if not snapshots:
            st.caption("No snapshots available to display.")
        else:
            ch1, ch2 = st.columns([3.0, 2.0])
            with ch1:
                st.plotly_chart(
                    _build_diverging_imbalance_chart(snapshots),
                    width="stretch",
                    key="nyse_diverging_bar_chart",
                )
            with ch2:
                sector_data = summary.get("sector_breakdown", [])
                if sector_data:
                    st.plotly_chart(
                        _build_sector_imbalance_chart(sector_data),
                        width="stretch",
                        key="nyse_sector_bar_chart",
                    )
            st.markdown("#### Snapshot Universe")
            df = build_imbalance_dataframe(snapshots)
            st.dataframe(df, width="stretch", hide_index=True)

    with tab_drilldown:
        if not snapshots:
            st.caption("Load a live feed or switch to Synthetic Auction Replay (SIM) to inspect ticker trajectories.")
        else:
            sym_options = [str(s.get("symbol", "")) for s in snapshots if s.get("symbol")]
            selected_sym = st.selectbox("Select Ticker", options=sym_options, key="nyse_drilldown_symbol")
            hist_payload = service.get_history(
                symbol=selected_sym,
                auction_type=auction_type,
                sim=is_sim,
                limit=40,
            )
            history = hist_payload.get("history", [])
            analytics = hist_payload.get("analytics", {})

            if not history:
                st.info(f"No intraday trajectory history found for {selected_sym}.")
            else:
                m1, m2, m3, m4 = st.columns(4)
                with m1:
                    st.metric(
                        "Delta Imbalance",
                        f"{int(analytics.get('delta_imbalance_shares', 0) or 0):+,} sh",
                        _fmt_usd_compact(float(analytics.get("delta_imbalance_notional", 0.0) or 0.0)),
                    )
                with m2:
                    st.metric(
                        "Paired Growth",
                        f"{float(analytics.get('paired_growth_pct', 0.0) or 0.0):+.1f}%",
                        f"{int(analytics.get('paired_growth_shares', 0) or 0):+,} sh",
                    )
                with m3:
                    flipped = bool(analytics.get("side_flipped", False))
                    flip_cnt = int(analytics.get("flip_count", 0) or 0)
                    st.metric(
                        "Side Flipped",
                        f"YES ({flip_cnt}x)" if flipped else "NO",
                        "Opposite sweep detected" if flipped else "Consistent side",
                    )
                with m4:
                    st.metric(
                        "Price Drift",
                        f"{float(analytics.get('price_drift_bps', 0.0) or 0.0):+.1f} bps",
                        "First → Latest",
                    )

                dc1, dc2 = st.columns(2)
                with dc1:
                    st.plotly_chart(
                        _build_trajectory_liquidity_chart(history, selected_sym),
                        width="stretch",
                        key="nyse_drill_liquidity_chart",
                    )
                with dc2:
                    st.plotly_chart(
                        _build_trajectory_price_chart(history, selected_sym),
                        width="stretch",
                        key="nyse_drill_price_chart",
                    )

    with tab_sim:
        _render_simulator_and_upload_tab(service)


__all__ = [
    "IMBALANCE_DF_COLUMNS",
    "build_imbalance_dataframe",
    "generate_sample_pillar_csv",
    "render_nyse_imbalance_tab",
]
