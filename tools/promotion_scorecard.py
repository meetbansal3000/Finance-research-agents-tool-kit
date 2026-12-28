"""
tools/promotion_scorecard.py - Desk V2 20-Trading-Day Paper Soak Promotion Scorecard.

Evaluates institutional promotion gates prior to scaling live paper/production allocation:
1. Sample Completeness: >= 20 completed trading sessions (`"PENDING"` while accumulating)
2. Accounting Integrity: 0 unresolved `RECON_BREAK` days (`|Recon Diff| <= $0.05`)
3. Control Integrity: 0 duplicate-lot incidents & 0 uncontained circuit-breaker failures
4. Performance & Friction: positive net-of-TCA expectancy, profit factor >= 1.25, drift <= 25 bps
5. Drawdown Discipline: max daily realized drawdown <= 2.0% & peak-to-trough <= 6.0%
6. Verification Gate: replay harness & chaos recovery suite passing
"""

from __future__ import annotations

import datetime
import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from tools.desk_config import DeskV2Config, load_desk_v2_config
from tools.desk_data_loader import (
    DEFAULT_JOURNAL_DIR,
    load_auto_pilot_snapshot,
    load_blocked_trades_log,
    load_drift_summaries,
    load_portfolio_state,
    load_shadow_trades,
)
from tools.eod_report import generate_eod_report
from tools.sleeve_tracker import compute_sleeve_attribution

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPORTS_DIR = PROJECT_ROOT / "reports"


def _load_eod_audit_files(reports_dir: Path, limit: int = 60) -> List[Dict[str, Any]]:
    base_dir = os.path.normpath(os.path.abspath(str(reports_dir)))
    if "\x00" in base_dir or not os.path.isdir(base_dir):
        return []
    rows: List[Dict[str, Any]] = []
    for fp in sorted(Path(base_dir).glob("eod_audit_*.json"), reverse=True)[: max(1, int(limit))]:
        try:
            norm_fp = os.path.normpath(os.path.abspath(str(fp)))
            if not norm_fp.startswith(base_dir + os.sep):
                continue
            with open(norm_fp, "r", encoding="utf-8") as fh:
                parsed = json.load(fh)
            if isinstance(parsed, dict):
                rows.append(parsed)
        except Exception:
            continue
    return rows


def _compute_peak_and_daily_drawdown_pct(
    closed_trades: Sequence[Dict[str, Any]],
    eod_audits: Sequence[Dict[str, Any]],
    *,
    initial_capital: float,
) -> Dict[str, float]:
    base = max(1.0, float(initial_capital or 100_000.0))
    daily_pnl: Dict[str, float] = {}
    eq_curve = [base]
    running_eq = base

    for tr in closed_trades:
        pnl = float(tr.get("net_realized_pnl", tr.get("realized_pnl", 0.0)) or 0.0)
        day = str(tr.get("closed_at") or tr.get("timestamp") or "")[:10]
        if day:
            daily_pnl[day] = daily_pnl.get(day, 0.0) + pnl
        running_eq += pnl
        eq_curve.append(running_eq)

    max_daily_dd_pct = 0.0
    for pnl in daily_pnl.values():
        if pnl < 0:
            max_daily_dd_pct = max(max_daily_dd_pct, abs(pnl) / base)

    for aud in eod_audits:
        for r in aud.get("reconciliation") or []:
            if r.get("desk") == "Meridian Paper Desk" and r.get("available"):
                nd_pct = float(r.get("net_day_pct", 0.0) or 0.0) / 100.0
                if nd_pct < 0:
                    max_daily_dd_pct = max(max_daily_dd_pct, abs(nd_pct))

    peak = eq_curve[0]
    peak_to_trough = 0.0
    for val in eq_curve:
        if val > peak:
            peak = val
        if peak > 0:
            peak_to_trough = max(peak_to_trough, (peak - val) / peak)

    return {
        "max_daily_drawdown_pct": round(max_daily_dd_pct, 4),
        "peak_to_trough_drawdown_pct": round(peak_to_trough, 4),
    }


def _count_duplicate_equity_lots(positions: Sequence[Dict[str, Any]], blocked_trades: Sequence[Dict[str, Any]]) -> int:
    seen: set[tuple[str, str]] = set()
    dups = 0
    for p in positions:
        ac = str(p.get("asset_class") or "Equities")
        if ac != "Equities":
            continue
        key = (str(p.get("symbol") or "").upper(), str(p.get("side") or "BUY").upper())
        if key in seen:
            dups += 1
        else:
            seen.add(key)

    # Note: blocked DUPLICATE_SYMBOL entries mean the guard prevented duplicates;
    # only actual duplicate open lots or explicit duplicate-lot leakage count as failures.
    for b in blocked_trades:
        if str(b.get("rule") or "").upper() == "DUPLICATE_LOT_LEAKED":
            dups += 1
    return dups


def evaluate_promotion_scorecard(
    *,
    journal_dir: Optional[os.PathLike[str] | str] = None,
    reports_dir: Optional[os.PathLike[str] | str] = None,
    config: Optional[DeskV2Config] = None,
    portfolio_state: Optional[Dict[str, Any]] = None,
    drift_summaries: Optional[Sequence[Dict[str, Any]]] = None,
    eod_audits: Optional[Sequence[Dict[str, Any]]] = None,
    blocked_trades: Optional[Sequence[Dict[str, Any]]] = None,
    shadow_trades: Optional[Sequence[Dict[str, Any]]] = None,
    uncontained_cb_failures: int = 0,
    verification_suite_passed: Optional[bool] = None,
    walk_forward_summary: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Evaluate all 6 institutional promotion gates over the configured soak window (20 days).
    Returns `"IN_PROGRESS"` when < 20 days have completed with zero failures, `"READY"` when
    every gate passes, or `"BLOCKED"` when any risk/accounting/performance gate fails.
    """
    cfg = config or load_desk_v2_config()
    j_dir = Path(journal_dir) if journal_dir is not None else DEFAULT_JOURNAL_DIR
    r_dir = Path(reports_dir) if reports_dir is not None else DEFAULT_REPORTS_DIR

    pf = portfolio_state if portfolio_state is not None else load_portfolio_state(journal_dir=j_dir)
    drifts = list(drift_summaries) if drift_summaries is not None else load_drift_summaries(journal_dir=j_dir, limit=60)
    audits = list(eod_audits) if eod_audits is not None else _load_eod_audit_files(r_dir, limit=60)
    blocked = list(blocked_trades) if blocked_trades is not None else load_blocked_trades_log(journal_dir=j_dir, limit=500)
    shadows = list(shadow_trades) if shadow_trades is not None else load_shadow_trades(journal_dir=j_dir, limit=500)
    ap_snap = load_auto_pilot_snapshot(journal_dir=j_dir)

    closed_trades = list(pf.get("closed_trades") or [])
    positions = list(pf.get("positions") or [])
    init_cash = max(1.0, float(pf.get("initial_cash", 100_000.0) or 100_000.0))

    session_dates = set()
    for aud in audits:
        d = str(aud.get("report_date") or "").strip()
        if d:
            session_dates.add(d)
    for dr in drifts:
        d = str(dr.get("session_date") or "").strip()
        if d:
            session_dates.add(d)
    for ct in closed_trades:
        d = str(ct.get("closed_at") or "")[:10]
        if len(d) == 10:
            session_dates.add(d)

    days_completed = len(session_dates)
    target_days = int(cfg.soak_target_trading_days)

    # Gate 1: Sample Completeness
    sample_status = "PASS" if days_completed >= target_days else "PENDING"

    # Gate 2: Accounting Integrity
    recon_breaks = 0
    for aud in audits:
        if aud.get("has_recon_break"):
            recon_breaks += 1
            continue
        for r in aud.get("reconciliation") or []:
            if r.get("available") and not r.get("recon_ok", abs(float(r.get("recon_diff_usd", 0.0) or 0.0)) <= 0.05):
                recon_breaks += 1
    if not audits and (positions or closed_trades):
        live_eod = generate_eod_report(
            journal_dir=j_dir,
            portfolio_state=pf,
            skip_alpaca_api=True,
            persist=False,
            desk_v2_config=cfg,
        )
        if live_eod.get("has_recon_break"):
            recon_breaks += 1
    recon_status = "PASS" if recon_breaks == 0 else "FAIL"

    # Gate 3: Control Integrity (duplicate lots + uncontained circuit-breaker failures)
    dup_lots = _count_duplicate_equity_lots(positions, blocked)
    cb_state = (ap_snap.get("state") or {}).get("daily_circuit_breakers") or {}
    # If breaker tripped and blocked trades happened safely, that's contained; caller can pass explicit failures
    eff_cb_failures = int(uncontained_cb_failures)
    if cb_state.get("uncontained_failure"):
        eff_cb_failures += 1
    ctrl_status = "PASS" if (dup_lots == 0 and eff_cb_failures == 0) else "FAIL"

    # Gate 4: Performance & Friction (Net-of-TCA expectancy > 0, PF >= 1.25, Drift <= 25 bps)
    attrib = compute_sleeve_attribution(
        closed_trades=closed_trades,
        shadow_trades=shadows,
        config=cfg,
        capital_base=init_cash,
    )
    live_rows = [r for r in attrib["rows"] if r["execution_mode"] == "live" and r["trade_count"] > 0]
    live_trade_cnt = sum(r["trade_count"] for r in live_rows)
    live_net_pnl = sum(r["net_pnl_usd"] for r in live_rows)
    live_expectancy = round(live_net_pnl / live_trade_cnt, 2) if live_trade_cnt > 0 else 0.0

    gross_wins = sum(
        float(t.get("net_realized_pnl", t.get("realized_pnl", 0.0)) or 0.0)
        for t in closed_trades
        if float(t.get("net_realized_pnl", t.get("realized_pnl", 0.0)) or 0.0) > 0
    )
    gross_losses = sum(
        abs(float(t.get("net_realized_pnl", t.get("realized_pnl", 0.0)) or 0.0))
        for t in closed_trades
        if float(t.get("net_realized_pnl", t.get("realized_pnl", 0.0)) or 0.0) < 0
    )
    agg_pf = (
        round(gross_wins / gross_losses, 2)
        if gross_losses > 0
        else (round(gross_wins, 2) if gross_wins > 0 else 0.0)
    )
    slippages = [abs(float(d.get("mean_slippage_bps", 0.0) or 0.0)) for d in drifts if int(d.get("paired_count", 0) or 0) > 0]
    avg_drift_bps = round(sum(slippages) / len(slippages), 2) if slippages else 0.0

    drift_ok = avg_drift_bps <= float(cfg.promotion_max_drift_bps)
    if live_trade_cnt == 0 and not drifts:
        perf_status = "PENDING"
    elif live_trade_cnt == 0:
        perf_status = "PENDING" if drift_ok else "FAIL"
    else:
        perf_ok = (
            live_expectancy > 0.0
            and agg_pf >= float(cfg.promotion_min_profit_factor)
            and drift_ok
            and all(r["net_expectancy_usd"] > 0.0 for r in live_rows)
        )
        perf_status = "PASS" if perf_ok else "FAIL"

    # Gate 5: Drawdown Discipline
    dd = _compute_peak_and_daily_drawdown_pct(closed_trades, audits, initial_capital=init_cash)
    dd_ok = (
        dd["max_daily_drawdown_pct"] <= float(cfg.promotion_max_daily_drawdown_pct)
        and dd["peak_to_trough_drawdown_pct"] <= float(cfg.promotion_max_peak_drawdown_pct)
    )
    dd_status = "PASS" if dd_ok else "FAIL"

    # Gate 6: Verification Gate (replay & chaos suite)
    if verification_suite_passed is True:
        verif_status = "PASS"
        verif_val = "Passing (Replay + Chaos)"
    elif verification_suite_passed is False:
        verif_status = "FAIL"
        verif_val = "Failed"
    else:
        verif_status = "PENDING"
        verif_val = "Not recorded in scorecard payload"

    gates = [
        {
            "Gate": "Sample Completeness",
            "Status": sample_status,
            "Observed": f"{days_completed} / {target_days} days",
            "Threshold": f">= {target_days} trading days",
            "Detail": "Accumulating 20-day paper soak sessions." if sample_status == "PENDING" else "20-day soak complete.",
        },
        {
            "Gate": "Accounting Integrity",
            "Status": recon_status,
            "Observed": f"{recon_breaks} recon breaks",
            "Threshold": "0 RECON_BREAK (|diff| <= $0.05)",
            "Detail": "All evaluated sessions reconciled cleanly." if recon_breaks == 0 else f"{recon_breaks} reconciliation break(s) detected.",
        },
        {
            "Gate": "Control Integrity",
            "Status": ctrl_status,
            "Observed": f"{dup_lots} dup lots, {eff_cb_failures} CB failures",
            "Threshold": "0 duplicate lots & 0 uncontained CB failures",
            "Detail": "Atomic dedup & circuit breakers intact." if ctrl_status == "PASS" else "Control violation detected.",
        },
        {
            "Gate": "Performance & Friction",
            "Status": perf_status,
            "Observed": f"Exp=${live_expectancy:+.2f}, PF={agg_pf:.2f}, Drift={avg_drift_bps:.1f}bps",
            "Threshold": f"Exp>$0, PF>={cfg.promotion_min_profit_factor:.2f}, Drift<={cfg.promotion_max_drift_bps:.0f}bps",
            "Detail": "Awaiting live closed sample." if perf_status == "PENDING" else ("All active sleeves positive net-of-TCA." if perf_status == "PASS" else "Sleeve expectancy/PF/drift below promotion threshold."),
        },
        {
            "Gate": "Drawdown Discipline",
            "Status": dd_status,
            "Observed": f"Daily={dd['max_daily_drawdown_pct'] * 100:.2f}%, Peak={dd['peak_to_trough_drawdown_pct'] * 100:.2f}%",
            "Threshold": f"Daily<={cfg.promotion_max_daily_drawdown_pct * 100:.1f}%, Peak<={cfg.promotion_max_peak_drawdown_pct * 100:.1f}%",
            "Detail": "Within intraday & peak-to-trough bounds." if dd_status == "PASS" else "Drawdown cap exceeded.",
        },
        {
            "Gate": "Chaos & Replay Verification",
            "Status": verif_status,
            "Observed": verif_val,
            "Threshold": "Replay & Chaos suites passing",
            "Detail": "Verified offline macro replay + chaos recovery." if verif_status == "PASS" else "Run replay_harness + test_chaos_recovery to record pass.",
        },
    ]

    statuses = {g["Status"] for g in gates}
    if "FAIL" in statuses:
        overall_status = "BLOCKED"
    elif statuses == {"PASS"}:
        overall_status = "READY"
    else:
        overall_status = "IN_PROGRESS"

    return {
        "available": True,
        "status": overall_status,
        "trading_days_completed": days_completed,
        "target_trading_days": target_days,
        "all_gates_passed": overall_status == "READY",
        "gates": gates,
        "summary": {
            "recon_breaks": recon_breaks,
            "duplicate_lot_incidents": dup_lots,
            "uncontained_cb_failures": eff_cb_failures,
            "live_trades": live_trade_cnt,
            "live_net_expectancy_usd": live_expectancy,
            "aggregate_profit_factor": agg_pf,
            "mean_drift_bps": avg_drift_bps,
            "max_daily_drawdown_pct": dd["max_daily_drawdown_pct"],
            "peak_to_trough_drawdown_pct": dd["peak_to_trough_drawdown_pct"],
        },
        "walk_forward": (
            {
                "available": True,
                "wfe_ratio": (
                    float((walk_forward_summary.get("walk_forward_efficiency") or {}).get("wfe_ratio"))
                    if (walk_forward_summary.get("walk_forward_efficiency") or {}).get("wfe_ratio") is not None
                    else None
                ),
                "wfe_status": (walk_forward_summary.get("walk_forward_efficiency") or {}).get("wfe_status"),
                "net_alpha_vs_spy_pct": float(walk_forward_summary.get("net_alpha_vs_spy_pct", 0.0) or 0.0),
                "sharpe_ratio": float((walk_forward_summary.get("metrics") or {}).get("sharpe_ratio", 0.0) or 0.0),
                "total_trades": int(walk_forward_summary.get("total_trades", 0) or 0),
            }
            if walk_forward_summary
            else {"available": False}
        ),
        "evaluated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


def save_promotion_scorecard(
    scorecard: Dict[str, Any],
    *,
    journal_dir: Optional[os.PathLike[str] | str] = None,
    scorecard_path: Optional[os.PathLike[str] | str] = None,
) -> Path:
    """Atomically write the evaluated promotion scorecard to `journal/promotion_scorecard.json`."""
    j_dir = Path(journal_dir) if journal_dir is not None else DEFAULT_JOURNAL_DIR
    base_dir = os.path.normpath(os.path.abspath(str(j_dir)))
    if "\x00" in base_dir:
        raise ValueError(f"Invalid journal directory: {base_dir!r}")

    if scorecard_path is not None:
        raw_target = str(scorecard_path)
        if "\x00" in raw_target:
            raise ValueError("Invalid null byte in scorecard_path")
        target_path = os.path.normpath(os.path.abspath(raw_target))
        target_base = os.path.normpath(os.path.abspath(os.path.dirname(target_path)))
    else:
        target_base = base_dir
        target_path = os.path.normpath(os.path.abspath(os.path.join(target_base, "promotion_scorecard.json")))

    if not target_path.startswith(target_base + os.sep):
        raise ValueError(f"Unsafe scorecard path outside base directory: {target_path!r}")

    os.makedirs(target_base, exist_ok=True)
    target_name = os.path.basename(target_path)
    tmp_path = os.path.normpath(
        os.path.abspath(os.path.join(target_base, f"{target_name}.tmp.{os.getpid()}.{threading.get_ident()}"))
    )
    if not tmp_path.startswith(target_base + os.sep):
        raise ValueError(f"Unsafe temp scorecard path outside base directory: {tmp_path!r}")

    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(scorecard, indent=2, default=str) + "\n")
    os.replace(tmp_path, target_path)
    return Path(target_path)
