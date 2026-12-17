"""
tools/eod_report.py - Canonical Institutional End-of-Day Audit Generator (task-45).

Produces deterministic Markdown + JSON EOD reports covering:
1. Dual-Desk Equity Reconciliation (Alpaca Paper & Meridian Paper Desk) with explicit `Recon Diff ($)`
2. Dual-Desk Exposure & Sector/Beta Risk (Long $, Short $, Gross x, Net %, Net Beta %, Top Sector %)
3. Itemized TCA v2 Friction & Alpaca-vs-Meridian Drift Summary
4. Strategy Sleeve Attribution (`signal_source` x `horizon`, live vs. shadow)
5. Top 5 Winners / Top 5 Losers, Exit-Reason Distribution & Blocked-Trade Summary

CLI usage:
    python -m tools.eod_report --date YYYY-MM-DD
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

from tools.broker_client import AlpacaBrokerClient
from tools.desk_config import DeskV2Config, load_desk_v2_config
from tools.desk_data_loader import (
    DEFAULT_JOURNAL_DIR,
    load_blocked_trades_log,
    load_drift_summaries,
    load_portfolio_state,
    load_shadow_trades,
)
from tools.risk_budget import compute_portfolio_dollar_beta, get_gics_sector
from tools.sleeve_tracker import compute_sleeve_attribution

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPORTS_DIR = PROJECT_ROOT / "reports"
ET_TZ = ZoneInfo("America/New_York")


def compute_equity_reconciliation(
    *,
    desk_name: str,
    start_equity: float,
    realized_pnl: float,
    unrealized_pnl: float,
    fees_tca_usd: float,
    current_equity: float,
    tolerance_usd: float = 0.05,
    available: bool = True,
    status_note: str = "OK",
) -> Dict[str, Any]:
    """Compute exact equity reconciliation row and flag discrepancies > tolerance ($0.05)."""
    expected_equity = round(
        float(start_equity) + float(realized_pnl) + float(unrealized_pnl) - float(fees_tca_usd),
        2,
    )
    recon_diff = round(float(current_equity) - expected_equity, 2)
    net_day_usd = round(float(current_equity) - float(start_equity), 2)
    net_day_pct = round((net_day_usd / float(start_equity)) * 100.0, 2) if float(start_equity) > 0 else 0.0
    recon_ok = (not available) or (abs(recon_diff) <= float(tolerance_usd))
    return {
        "desk": desk_name,
        "available": bool(available),
        "start_equity": round(float(start_equity), 2),
        "realized_pnl": round(float(realized_pnl), 2),
        "unrealized_pnl": round(float(unrealized_pnl), 2),
        "fees_tca_usd": round(float(fees_tca_usd), 2),
        "net_day_usd": net_day_usd,
        "net_day_pct": net_day_pct,
        "current_equity": round(float(current_equity), 2),
        "expected_equity": expected_equity,
        "recon_diff_usd": recon_diff,
        "recon_ok": recon_ok,
        "status": status_note if not available else ("RECON_OK" if recon_ok else "RECON_BREAK"),
    }


def compute_desk_exposure(
    *,
    desk_name: str,
    positions: Sequence[Dict[str, Any]],
    equity_usd: float,
    available: bool = True,
    custom_sector_map: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Compute Long $, Short $, Gross x, Net %, Net Beta %, and Top Sector Gross % for one desk."""
    eq = float(equity_usd or 0.0)
    long_usd = 0.0
    short_usd = 0.0
    sector_gross: Dict[str, float] = {}

    for pos in positions:
        sym = str(pos.get("symbol") or "").strip().upper()
        qty = abs(float(pos.get("quantity") if pos.get("quantity") is not None else pos.get("qty", 0.0) or 0.0))
        px = float(pos.get("current_price") or pos.get("entry_price") or 0.0)
        mult = float(pos.get("multiplier") or 1.0)
        raw_mv = float(pos.get("market_value") or 0.0)
        notional = abs(qty * px * mult) if (qty > 0 and px > 0) else abs(raw_mv)
        if notional <= 0.0:
            continue

        side_str = str(pos.get("side") or "").upper()
        if not side_str:
            signed_qty = float(pos.get("qty") or pos.get("quantity") or 0.0)
            side_str = "SELL" if (signed_qty < 0 or raw_mv < 0) else "BUY"

        if side_str in ("SELL", "SHORT"):
            short_usd += notional
        else:
            long_usd += notional

        sec = get_gics_sector(sym, custom_sector_map=custom_sector_map)
        sector_gross[sec] = sector_gross.get(sec, 0.0) + notional

    gross_usd = long_usd + short_usd
    net_usd = long_usd - short_usd
    gross_x = round(gross_usd / eq, 3) if eq > 0 else 0.0
    net_pct = round((net_usd / eq) * 100.0, 2) if eq > 0 else 0.0

    # Normalize Alpaca-style position dicts cleanly for dollar-beta computation
    norm_positions = []
    for pos in positions:
        p = dict(pos)
        if "quantity" not in p and "qty" in p:
            p["quantity"] = abs(float(p.get("qty") or 0.0))
        if "side" not in p:
            raw_q = float(pos.get("qty") or pos.get("quantity") or 0.0)
            raw_mv = float(pos.get("market_value") or 0.0)
            p["side"] = "SELL" if (raw_q < 0 or raw_mv < 0) else "BUY"
        norm_positions.append(p)

    beta_stats = compute_portfolio_dollar_beta(norm_positions, max(1.0, eq))
    net_beta_pct = round(float(beta_stats.get("net_beta_exposure", 0.0)) * 100.0, 2) if eq > 0 else 0.0

    top_sector = "NONE"
    top_sec_pct = 0.0
    if sector_gross and eq > 0:
        top_sector, top_val = max(sector_gross.items(), key=lambda kv: kv[1])
        top_sec_pct = round((top_val / eq) * 100.0, 2)

    return {
        "desk": desk_name,
        "available": bool(available),
        "open_positions": len(norm_positions),
        "long_usd": round(long_usd, 2),
        "short_usd": round(short_usd, 2),
        "gross_usd": round(gross_usd, 2),
        "gross_x": gross_x,
        "net_usd": round(net_usd, 2),
        "net_pct": net_pct,
        "net_beta_pct": net_beta_pct,
        "top_sector": top_sector,
        "top_sector_gross_pct": top_sec_pct,
    }


def _reconcile_meridian_desk(
    pf: Dict[str, Any],
    *,
    day_start_equity: Optional[float] = None,
) -> Dict[str, Any]:
    """Reconcile Meridian Paper Desk accounting cleanly (`Recon Diff = $0.00` when healthy)."""
    closed_trades = list(pf.get("closed_trades") or [])
    positions = list(pf.get("positions") or [])

    entry_tca_open = sum(
        float((p.get("tca") or {}).get("total_friction_usd", 0.0) or 0.0)
        for p in positions
        if p.get("entry_tca_applied", True)
    )
    tca_closed = sum(
        float(ct.get("entry_tca_friction_usd", (ct.get("entry_tca") or {}).get("total_friction_usd", 0.0)) or 0.0)
        + float(ct.get("exit_tca_friction_usd", 0.0) or 0.0)
        for ct in closed_trades
    )
    borrow_open = sum(float(p.get("accumulated_borrow_fees", 0.0) or 0.0) for p in positions)
    borrow_closed = sum(float(ct.get("accumulated_borrow_fees", ct.get("borrow_cost", 0.0)) or 0.0) for ct in closed_trades)
    div_open = sum(float(p.get("accumulated_dividends", 0.0) or 0.0) for p in positions)
    div_closed = sum(float(ct.get("accumulated_dividends", 0.0) or 0.0) for ct in closed_trades)

    total_fees = round(entry_tca_open + tca_closed + borrow_open + borrow_closed - div_open - div_closed, 2)
    gross_realized = round(
        sum(
            float(
                ct.get(
                    "gross_realized_pnl",
                    float(ct.get("realized_pnl", 0.0) or 0.0)
                    + float(ct.get("entry_tca_friction_usd", (ct.get("entry_tca") or {}).get("total_friction_usd", 0.0)) or 0.0)
                    + float(ct.get("exit_tca_friction_usd", 0.0) or 0.0)
                    + float(ct.get("accumulated_borrow_fees", ct.get("borrow_cost", 0.0)) or 0.0)
                    - float(ct.get("accumulated_dividends", 0.0) or 0.0),
                )
            )
            for ct in closed_trades
        ),
        2,
    )
    net_unreal = float(pf.get("total_unrealized_pnl", 0.0) or 0.0)
    gross_unrealized = round(net_unreal + entry_tca_open + borrow_open - div_open, 2)

    init_eq = float(day_start_equity if day_start_equity is not None else pf.get("initial_cash", pf.get("total_equity", 0.0)) or 0.0)
    curr_eq = float(pf.get("total_equity", init_eq) or init_eq)

    return compute_equity_reconciliation(
        desk_name="Meridian Paper Desk",
        start_equity=init_eq,
        realized_pnl=gross_realized,
        unrealized_pnl=gross_unrealized,
        fees_tca_usd=total_fees,
        current_equity=curr_eq,
        available=True,
        status_note="OK",
    )


def reconcile_meridian_vs_alpaca_positions(
    meridian_positions: Optional[Sequence[Dict[str, Any]]],
    alpaca_positions: Optional[Sequence[Dict[str, Any]]],
) -> Dict[str, Any]:
    """Compare signed equity quantities between Meridian and Alpaca positions using normalized symbols."""
    m_qty: Dict[str, float] = {}
    for p in meridian_positions or []:
        if str(p.get("asset_class") or "Equities").strip() != "Equities":
            continue
        sym = AlpacaBrokerClient._normalize_alpaca_symbol(str(p.get("symbol") or ""))
        if not sym:
            continue
        raw_q = float(p.get("quantity", 0.0) or 0.0)
        signed_q = -abs(raw_q) if str(p.get("side") or "BUY").strip().upper() == "SELL" else abs(raw_q)
        m_qty[sym] = round(m_qty.get(sym, 0.0) + signed_q, 6)

    a_qty: Dict[str, float] = {}
    for p in alpaca_positions or []:
        sym = AlpacaBrokerClient._normalize_alpaca_symbol(str(p.get("symbol") or ""))
        if not sym:
            continue
        raw_q = float(p.get("qty", p.get("quantity", 0.0)) or 0.0)
        side = str(p.get("side") or "long").strip().lower()
        signed_q = -abs(raw_q) if side == "short" else abs(raw_q)
        a_qty[sym] = round(a_qty.get(sym, 0.0) + signed_q, 6)

    discrepancies: List[Dict[str, Any]] = []
    matched = 0
    for sym in sorted(set(m_qty.keys()) | set(a_qty.keys())):
        mq = m_qty.get(sym, 0.0)
        aq = a_qty.get(sym, 0.0)
        delta = round(mq - aq, 6)
        if abs(delta) > 1e-4:
            discrepancies.append({
                "symbol": sym,
                "meridian_qty": mq,
                "alpaca_qty": aq,
                "delta_qty": delta,
            })
        elif abs(mq) > 1e-4:
            matched += 1

    return {
        "available": True,
        "position_recon_ok": len(discrepancies) == 0,
        "matched_symbols": matched,
        "meridian_symbols": len([v for v in m_qty.values() if abs(v) > 1e-4]),
        "alpaca_symbols": len([v for v in a_qty.values() if abs(v) > 1e-4]),
        "discrepancies": discrepancies,
    }


def _reconcile_alpaca_desk(
    alpaca_account: Optional[Dict[str, Any]],
    alpaca_positions: Optional[Sequence[Dict[str, Any]]],
    *,
    alpaca_realized_pnl: Optional[float] = None,
    alpaca_fees_usd: float = 0.0,
) -> Dict[str, Any]:
    if not alpaca_account or alpaca_account.get("available") is False or float(alpaca_account.get("equity_usd", 0.0) or 0.0) <= 0:
        return compute_equity_reconciliation(
            desk_name="Alpaca Paper",
            start_equity=0.0,
            realized_pnl=0.0,
            unrealized_pnl=0.0,
            fees_tca_usd=0.0,
            current_equity=0.0,
            available=False,
            status_note="NOT_CONFIGURED",
        )

    eq = float(alpaca_account.get("equity_usd") or 0.0)
    last_eq = float(alpaca_account.get("last_equity_usd") or eq)
    unreal = round(
        sum(float(p.get("unrealized_pnl_usd", p.get("unrealized_pl", p.get("unrealized_pnl", 0.0))) or 0.0) for p in (alpaca_positions or [])),
        2,
    )
    fees = round(float(alpaca_account.get("fees_usd", alpaca_fees_usd) or 0.0), 2)
    if alpaca_realized_pnl is not None:
        realized = round(float(alpaca_realized_pnl), 2)
    elif alpaca_account.get("realized_pl") is not None:
        realized = round(float(alpaca_account["realized_pl"]), 2)
    else:
        # Derive net realized when broker only provides equity, last_equity & unrealized_pl
        realized = round((eq - last_eq) - unreal + fees, 2)

    return compute_equity_reconciliation(
        desk_name="Alpaca Paper",
        start_equity=last_eq,
        realized_pnl=realized,
        unrealized_pnl=unreal,
        fees_tca_usd=fees,
        current_equity=eq,
        available=True,
        status_note="OK",
    )


def _summarize_tca_breakdown(closed_trades: Sequence[Dict[str, Any]], open_positions: Sequence[Dict[str, Any]]) -> Dict[str, float]:
    spread = 0.0
    slippage = 0.0
    borrow = 0.0
    total_entry = 0.0
    total_exit = 0.0

    for p in open_positions:
        tca = p.get("tca") or {}
        spread += float(tca.get("half_spread_cost_usd", tca.get("spread_cost", 0.0)) or 0.0)
        slippage += float(tca.get("market_impact_slippage_usd", tca.get("slippage_cost", 0.0)) or 0.0)
        borrow += float(p.get("accumulated_borrow_fees", 0.0) or 0.0)
        total_entry += float(tca.get("total_friction_usd", 0.0) or 0.0)

    for ct in closed_trades:
        e_tca = ct.get("entry_tca") or {}
        x_tca = ct.get("exit_tca") or {}
        spread += float(
            ct.get(
                "spread_cost",
                float(e_tca.get("half_spread_cost_usd", e_tca.get("spread_cost", 0.0)) or 0.0)
                + float(x_tca.get("half_spread_cost_usd", x_tca.get("spread_cost", 0.0)) or 0.0),
            )
            or 0.0
        )
        slippage += float(
            ct.get(
                "slippage_cost",
                float(e_tca.get("market_impact_slippage_usd", e_tca.get("slippage_cost", 0.0)) or 0.0)
                + float(x_tca.get("market_impact_slippage_usd", x_tca.get("slippage_cost", 0.0)) or 0.0),
            )
            or 0.0
        )
        borrow += float(ct.get("borrow_cost", ct.get("accumulated_borrow_fees", 0.0)) or 0.0)
        total_entry += float(ct.get("entry_tca_friction_usd", e_tca.get("total_friction_usd", 0.0)) or 0.0)
        total_exit += float(ct.get("exit_tca_friction_usd", x_tca.get("total_friction_usd", 0.0)) or 0.0)

    return {
        "spread_cost_usd": round(spread, 2),
        "slippage_cost_usd": round(slippage, 2),
        "borrow_cost_usd": round(borrow, 2),
        "entry_tca_usd": round(total_entry, 2),
        "exit_tca_usd": round(total_exit, 2),
        "total_tca_usd": round(total_entry + total_exit + borrow, 2),
    }


def generate_eod_report(
    *,
    report_date: Optional[str] = None,
    journal_dir: Optional[os.PathLike[str] | str] = None,
    output_dir: Optional[os.PathLike[str] | str] = None,
    portfolio_state: Optional[Dict[str, Any]] = None,
    day_start_equity: Optional[float] = None,
    alpaca_account: Optional[Dict[str, Any]] = None,
    alpaca_positions: Optional[Sequence[Dict[str, Any]]] = None,
    alpaca_realized_pnl: Optional[float] = None,
    alpaca_fees_usd: float = 0.0,
    skip_alpaca_api: bool = False,
    drift_summary: Optional[Dict[str, Any]] = None,
    shadow_trades: Optional[Sequence[Dict[str, Any]]] = None,
    blocked_trades: Optional[Sequence[Dict[str, Any]]] = None,
    desk_v2_config: Optional[DeskV2Config] = None,
    persist: bool = True,
) -> Dict[str, Any]:
    """Generate structured JSON + Markdown institutional EOD audit report (task-45)."""
    r_date = str(report_date or datetime.datetime.now(ET_TZ).date().isoformat()).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", r_date):
        raise ValueError(f"Invalid report_date format: {r_date!r}")
    j_dir = Path(journal_dir) if journal_dir is not None else DEFAULT_JOURNAL_DIR
    out_dir = Path(output_dir) if output_dir is not None else DEFAULT_REPORTS_DIR
    cfg = desk_v2_config or load_desk_v2_config()

    pf = portfolio_state if portfolio_state is not None else load_portfolio_state(journal_dir=j_dir)
    meridian_positions = list(pf.get("positions") or [])
    closed_trades = list(pf.get("closed_trades") or [])

    eff_alp_acct = alpaca_account
    eff_alp_pos = list(alpaca_positions) if alpaca_positions is not None else []
    if eff_alp_acct is None and not skip_alpaca_api:
        try:
            ap = AlpacaBrokerClient(is_paper=True)
            if ap.is_configured:
                eff_alp_acct = ap.get_account()
                eff_alp_pos = ap.get_positions()
        except Exception:
            eff_alp_acct = None
            eff_alp_pos = []

    meridian_recon = _reconcile_meridian_desk(pf, day_start_equity=day_start_equity)
    alpaca_recon = _reconcile_alpaca_desk(
        eff_alp_acct,
        eff_alp_pos,
        alpaca_realized_pnl=alpaca_realized_pnl,
        alpaca_fees_usd=alpaca_fees_usd,
    )
    position_recon = (
        reconcile_meridian_vs_alpaca_positions(meridian_positions, eff_alp_pos)
        if alpaca_recon["available"]
        else {
            "available": False,
            "position_recon_ok": True,
            "matched_symbols": 0,
            "meridian_symbols": 0,
            "alpaca_symbols": 0,
            "discrepancies": [],
        }
    )

    meridian_exp = compute_desk_exposure(
        desk_name="Meridian Paper Desk",
        positions=meridian_positions,
        equity_usd=meridian_recon["current_equity"],
        available=True,
    )
    alpaca_exp = compute_desk_exposure(
        desk_name="Alpaca Paper",
        positions=eff_alp_pos,
        equity_usd=alpaca_recon["current_equity"],
        available=alpaca_recon["available"],
    )

    tca_summary = _summarize_tca_breakdown(closed_trades, meridian_positions)

    if drift_summary is not None:
        eff_drift = dict(drift_summary)
    else:
        drifts = load_drift_summaries(journal_dir=j_dir, limit=30)
        matched = next((d for d in drifts if d.get("session_date") == r_date), drifts[0] if drifts else {})
        eff_drift = dict(matched) if isinstance(matched, dict) else {}

    eff_shadow = list(shadow_trades) if shadow_trades is not None else load_shadow_trades(journal_dir=j_dir, limit=500)
    eff_blocked = list(blocked_trades) if blocked_trades is not None else load_blocked_trades_log(journal_dir=j_dir, limit=500)

    sleeve_attr = compute_sleeve_attribution(
        closed_trades=closed_trades,
        shadow_trades=eff_shadow,
        config=cfg,
        capital_base=max(1.0, float(pf.get("initial_cash", 100_000.0) or 100_000.0)),
    )

    def _net_pnl(t: Dict[str, Any]) -> float:
        return float(t.get("net_realized_pnl", t.get("realized_pnl", 0.0)) or 0.0)

    sorted_wins = sorted([t for t in closed_trades if _net_pnl(t) > 0], key=_net_pnl, reverse=True)[:5]
    sorted_losses = sorted([t for t in closed_trades if _net_pnl(t) < 0], key=_net_pnl)[:5]

    exit_reason_counts: Dict[str, int] = {}
    for t in closed_trades:
        reason = str(t.get("close_reason") or "UNSPECIFIED").split("(", 1)[0].strip() or "UNSPECIFIED"
        exit_reason_counts[reason] = exit_reason_counts.get(reason, 0) + 1

    blocked_by_reason: Dict[str, int] = {}
    for b in eff_blocked:
        key = str(b.get("rule") or b.get("rejection_reason") or "UNKNOWN")
        blocked_by_reason[key] = blocked_by_reason.get(key, 0) + 1

    report_payload: Dict[str, Any] = {
        "report_date": r_date,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "reconciliation": [alpaca_recon, meridian_recon],
        "position_reconciliation": position_recon,
        "has_recon_break": (
            any(not r["recon_ok"] for r in (alpaca_recon, meridian_recon) if r["available"])
            or (alpaca_recon["available"] and not position_recon["position_recon_ok"])
        ),
        "exposure": [alpaca_exp, meridian_exp],
        "tca_v2": tca_summary,
        "drift": {
            "session_date": eff_drift.get("session_date", r_date),
            "paired_count": int(eff_drift.get("paired_count", 0) or 0),
            "mean_slippage_bps": float(eff_drift.get("mean_slippage_bps", 0.0) or 0.0),
            "mean_latency_seconds": float(eff_drift.get("mean_latency_seconds", 0.0) or 0.0),
            "total_pnl_divergence_usd": float(eff_drift.get("total_pnl_divergence_usd", 0.0) or 0.0),
        },
        "sleeve_attribution": sleeve_attr,
        "top_winners": [
            {"symbol": t.get("symbol"), "side": t.get("side"), "net_pnl": round(_net_pnl(t), 2), "signal_source": t.get("signal_source", "Unattributed")}
            for t in sorted_wins
        ],
        "top_losers": [
            {"symbol": t.get("symbol"), "side": t.get("side"), "net_pnl": round(_net_pnl(t), 2), "signal_source": t.get("signal_source", "Unattributed")}
            for t in sorted_losses
        ],
        "exit_reason_counts": exit_reason_counts,
        "blocked_trades_summary": blocked_by_reason,
    }

    md_text = render_eod_markdown(report_payload)
    report_payload["markdown"] = md_text

    if persist:
        base_dir = os.path.normpath(os.path.realpath(str(out_dir)))
        if "\x00" in base_dir:
            raise ValueError(f"Invalid output directory: {base_dir!r}")
        os.makedirs(base_dir, exist_ok=True)
        md_name = f"eod_audit_{r_date}.md"
        json_name = f"eod_audit_{r_date}.json"
        md_target = os.path.normpath(os.path.realpath(os.path.join(base_dir, md_name)))
        if not md_target.startswith(base_dir + os.sep):
            raise ValueError(f"Unsafe output path outside base directory: {md_target!r}")
        json_target = os.path.normpath(os.path.realpath(os.path.join(base_dir, json_name)))
        if not json_target.startswith(base_dir + os.sep):
            raise ValueError(f"Unsafe output path outside base directory: {json_target!r}")

        md_tmp = os.path.normpath(os.path.realpath(os.path.join(base_dir, f"{md_name}.tmp.{os.getpid()}.{threading.get_ident()}")))
        if not md_tmp.startswith(base_dir + os.sep):
            raise ValueError(f"Unsafe temp path outside base directory: {md_tmp!r}")
        with open(md_tmp, "w", encoding="utf-8") as fh:
            fh.write(md_text)
        os.replace(md_tmp, md_target)

        json_body = json.dumps(report_payload, indent=2, default=str) + "\n"
        json_tmp = os.path.normpath(os.path.realpath(os.path.join(base_dir, f"{json_name}.tmp.{os.getpid()}.{threading.get_ident()}")))
        if not json_tmp.startswith(base_dir + os.sep):
            raise ValueError(f"Unsafe temp path outside base directory: {json_tmp!r}")
        with open(json_tmp, "w", encoding="utf-8") as fh:
            fh.write(json_body)
        os.replace(json_tmp, json_target)

        report_payload["markdown_path"] = md_target
        report_payload["json_path"] = json_target

    return report_payload


def render_eod_markdown(report: Dict[str, Any]) -> str:
    """Format an EOD audit report payload into clean institutional Markdown."""
    r_date = report.get("report_date", "")
    lines: List[str] = [
        f"# Institutional EOD Risk & Attribution Audit — {r_date}",
        "",
        "## 1. Dual-Desk Equity Reconciliation",
        "",
        "| Desk | Start Equity | Realized P&L | Unrealized P&L | TCA / Fees | Net Day ($) | Net Day (%) | Current Equity | Recon Diff ($) | Status |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for r in report.get("reconciliation", []):
        diff_flag = f"**${r['recon_diff_usd']:+,.2f} (!)**" if (r["available"] and not r["recon_ok"]) else f"${r['recon_diff_usd']:+,.2f}"
        lines.append(
            f"| {r['desk']} | ${r['start_equity']:,.2f} | ${r['realized_pnl']:+,.2f} | "
            f"${r['unrealized_pnl']:+,.2f} | ${r['fees_tca_usd']:,.2f} | ${r['net_day_usd']:+,.2f} | "
            f"{r['net_day_pct']:+.2f}% | ${r['current_equity']:,.2f} | {diff_flag} | {r['status']} |"
        )

    lines.extend([
        "",
        "## 2. Dual-Desk Exposure & Factor Risk",
        "",
        "| Desk | Long ($) | Short ($) | Gross (x) | Net (%) | Net Beta (%) | Top Sector |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | :--- |",
    ])
    for e in report.get("exposure", []):
        lines.append(
            f"| {e['desk']} | ${e['long_usd']:,.2f} | ${e['short_usd']:,.2f} | "
            f"{e['gross_x']:.2f}x | {e['net_pct']:+.2f}% | {e['net_beta_pct']:+.2f}% | "
            f"{e['top_sector']} ({e['top_sector_gross_pct']:.1f}%) |"
        )

    tca = report.get("tca_v2") or {}
    drift = report.get("drift") or {}
    lines.extend([
        "",
        "## 3. TCA v2 Friction & Alpaca-Meridian Drift Summary",
        "",
        f"- **Spread Cost:** ${tca.get('spread_cost_usd', 0.0):,.2f} | **Slippage Cost:** ${tca.get('slippage_cost_usd', 0.0):,.2f} | **Borrow Cost:** ${tca.get('borrow_cost_usd', 0.0):,.2f} | **Total TCA:** ${tca.get('total_tca_usd', 0.0):,.2f}",
        f"- **Paired Fills:** {drift.get('paired_count', 0)} | **Mean Slippage:** {drift.get('mean_slippage_bps', 0.0):.2f} bps | **Mean Latency:** {drift.get('mean_latency_seconds', 0.0):.2f} s | **P&L Divergence:** ${drift.get('total_pnl_divergence_usd', 0.0):+,.2f}",
        "",
        "## 4. Strategy Sleeve Attribution (Signal Source x Horizon)",
        "",
        "| Sleeve | Horizon | Mode | Trades | Win Rate (%) | Profit Factor | Net P&L ($) | Sharpe |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
    ])
    for row in (report.get("sleeve_attribution") or {}).get("leaderboard", []):
        lines.append(
            f"| {row['signal_source']} | {row['horizon']} | {row['execution_mode']} | "
            f"{row['trade_count']} | {row['win_rate']:.1f}% | {row['profit_factor']} | "
            f"${row['net_pnl_usd']:+,.2f} | {row['sharpe']} |"
        )

    lines.extend(["", "## 5. Winners, Losers, Exit Reasons & Blocked Trades", ""])
    winners = report.get("top_winners") or []
    losers = report.get("top_losers") or []
    lines.append("**Top 5 Winners:** " + (", ".join(f"{w['symbol']} (${w['net_pnl']:+,.2f})" for w in winners) or "None"))
    lines.append("**Top 5 Losers:** " + (", ".join(f"{loss['symbol']} (${loss['net_pnl']:+,.2f})" for loss in losers) or "None"))
    exits = report.get("exit_reason_counts") or {}
    lines.append("**Exit Reasons:** " + (", ".join(f"{k}: {v}" for k, v in sorted(exits.items())) or "None"))
    blocked = report.get("blocked_trades_summary") or {}
    lines.append("**Blocked Trades:** " + (", ".join(f"{k}: {v}" for k, v in sorted(blocked.items())) or "None"))
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = argparse.ArgumentParser(description="Generate Institutional EOD Risk & Attribution Report (task-45)")
    parser.add_argument("--date", default=None, help="Report date YYYY-MM-DD (defaults to today ET)")
    parser.add_argument("--journal-dir", default=None, help="Optional journal directory override")
    parser.add_argument("--output-dir", default=None, help="Optional reports output directory")
    parser.add_argument("--skip-alpaca", action="store_true", help="Skip live Alpaca broker query")
    args = parser.parse_args()

    # Use realpath so Windows 8.3 short paths (e.g., RUNNER~1 vs runneradmin) and drive casing resolve identically across C:/D:
    proj_root = os.path.normpath(os.path.realpath(str(PROJECT_ROOT)))
    tmp_root = os.path.normpath(os.path.realpath(tempfile.gettempdir()))
    runner_tmp_env = os.environ.get("RUNNER_TEMP") or ""
    runner_tmp_root = os.path.normpath(os.path.realpath(runner_tmp_env)) if runner_tmp_env else ""

    safe_journal_dir: Optional[str] = None
    if args.journal_dir:
        raw_j = str(args.journal_dir)
        if "\x00" in raw_j:
            raise ValueError("Invalid null byte in --journal-dir")
        norm_j = os.path.normpath(os.path.realpath(raw_j))
        if norm_j == proj_root or norm_j.startswith(proj_root + os.sep):
            safe_journal_dir = norm_j
        elif norm_j == tmp_root or norm_j.startswith(tmp_root + os.sep):
            safe_journal_dir = norm_j
        elif runner_tmp_root and (norm_j == runner_tmp_root or norm_j.startswith(runner_tmp_root + os.sep)):
            safe_journal_dir = norm_j
        else:
            raise ValueError(f"Refusing --journal-dir outside project/temp root: {norm_j!r}")

    safe_output_dir: Optional[str] = None
    if args.output_dir:
        raw_o = str(args.output_dir)
        if "\x00" in raw_o:
            raise ValueError("Invalid null byte in --output-dir")
        norm_o = os.path.normpath(os.path.realpath(raw_o))
        if norm_o == proj_root or norm_o.startswith(proj_root + os.sep):
            safe_output_dir = norm_o
        elif norm_o == tmp_root or norm_o.startswith(tmp_root + os.sep):
            safe_output_dir = norm_o
        elif runner_tmp_root and (norm_o == runner_tmp_root or norm_o.startswith(runner_tmp_root + os.sep)):
            safe_output_dir = norm_o
        else:
            raise ValueError(f"Refusing --output-dir outside project/temp root: {norm_o!r}")

    if args.date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(args.date).strip()):
        raise ValueError(f"Invalid --date format: {args.date!r}")

    res = generate_eod_report(
        report_date=str(args.date).strip() if args.date else None,
        journal_dir=safe_journal_dir,
        output_dir=safe_output_dir,
        skip_alpaca_api=bool(args.skip_alpaca),
        persist=True,
    )
    out_line = f"EOD report written: {res.get('markdown_path')} | {res.get('json_path')}"
    try:
        print(out_line)
    except UnicodeEncodeError:
        print(out_line.encode("ascii", errors="replace").decode("ascii"))


if __name__ == "__main__":
    main()
