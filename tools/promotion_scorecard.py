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
import math
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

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
from tools.tca_model import TCAModelV2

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


# ---------------------------------------------------------------------------
# Phase 10A: 20-Day Paper Shadowing & Live TCA Calibration Evaluator
# ---------------------------------------------------------------------------


class PaperShadowConfig(BaseModel):
    """Configuration thresholds for Phase 10A 20-trading-day paper shadow evaluation."""

    model_config = ConfigDict(extra="ignore")

    target_shadow_days: int = Field(default=20, ge=1, le=252)
    max_allowed_tca_bps: float = Field(default=25.0, ge=0.0, le=500.0)
    max_ledger_drift_count: int = Field(default=0, ge=0, le=100)
    max_risk_breach_count: int = Field(default=0, ge=0, le=100)
    max_hot_path_p99_ms: float = Field(default=150.0, gt=0.0, le=10000.0)
    default_portfolio_beta: float = Field(default=1.0, ge=-5.0, le=5.0)
    assumed_tca_bps: Optional[float] = Field(default=None, ge=0.0, le=500.0)
    recon_tolerance_usd: float = Field(default=0.05, ge=0.0, le=100.0)
    attribution_tolerance_bps: float = Field(default=1.0, ge=0.0, le=100.0)


def _first_finite_float(rec: Dict[str, Any], keys: Sequence[str]) -> Optional[float]:
    for key in keys:
        val = rec.get(key)
        if val is None or isinstance(val, bool):
            continue
        try:
            f_val = float(val)
            if math.isfinite(f_val):
                return f_val
        except (TypeError, ValueError):
            continue
    return None


def _compute_fill_slippage_bps(fill: Dict[str, Any]) -> Optional[float]:
    """
    Compute signed adverse fill slippage in bps relative to the decision-bar / benchmark price.
      BUY:  ((realized - decision) / decision) * 10000
      SELL: ((decision - realized) / decision) * 10000
    Positive bps indicates worse fill execution than the decision benchmark.
    """
    decision_px = _first_finite_float(
        fill,
        (
            "decision_price",
            "decision_bar_price",
            "benchmark_price",
            "benchmark_entry_price",
            "meridian_price",
            "expected_price",
        ),
    )
    realized_px = _first_finite_float(
        fill,
        (
            "realized_price",
            "fill_price",
            "filled_avg_price",
            "alpaca_price",
            "effective_price",
            "effective_entry_price",
            "entry_price",
        ),
    )
    if decision_px is not None and decision_px > 0.0 and realized_px is not None and realized_px > 0.0:
        side = str(fill.get("side") or "BUY").strip().upper()
        if side == "SELL":
            return ((decision_px - realized_px) / decision_px) * 10000.0
        return ((realized_px - decision_px) / decision_px) * 10000.0

    explicit_bps = _first_finite_float(fill, ("slippage_bps", "empirical_slippage_bps"))
    return explicit_bps


def _estimate_modeled_tca_bps(
    fill: Dict[str, Any],
    *,
    desk_cfg: DeskV2Config,
    assumed_tca_bps: Optional[float] = None,
) -> float:
    """Resolve modeled TCAModelV2 friction bps for a single fill."""
    direct = _first_finite_float(fill, ("modeled_tca_bps", "expected_tca_bps", "assumed_tca_bps"))
    if direct is not None:
        return max(0.0, direct)

    tca_block = fill.get("tca")
    if isinstance(tca_block, dict):
        nested = _first_finite_float(tca_block, ("friction_basis_points",))
        if nested is not None:
            return max(0.0, nested)

    ref_px = _first_finite_float(
        fill,
        (
            "decision_price",
            "decision_bar_price",
            "benchmark_price",
            "benchmark_entry_price",
            "meridian_price",
            "realized_price",
            "fill_price",
            "filled_avg_price",
            "alpaca_price",
            "entry_price",
        ),
    )
    if ref_px is not None and ref_px > 0.0:
        qty = _first_finite_float(fill, ("quantity", "filled_qty", "paired_qty", "qty")) or 100.0
        adv = _first_finite_float(fill, ("average_daily_volume", "avg_volume")) or 500_000.0
        vol_pct = _first_finite_float(fill, ("daily_volatility_pct",)) or 1.80
        res = TCAModelV2.calculate_execution_costs(
            asset_class=str(fill.get("asset_class") or "Equities"),
            side=str(fill.get("side") or "BUY"),
            quantity=max(1.0, abs(qty)),
            price=ref_px,
            daily_volatility_pct=vol_pct,
            average_daily_volume=adv,
            recent_1m_volume=_first_finite_float(fill, ("recent_1m_volume",)),
            live_bid=_first_finite_float(fill, ("live_bid",)),
            live_ask=_first_finite_float(fill, ("live_ask",)),
            config=desk_cfg,
        )
        return float(res.get("friction_basis_points", 0.0) or 0.0)

    return float(assumed_tca_bps) if assumed_tca_bps is not None else 0.0


class PaperShadowEvaluator:
    """
    Phase 10A 20-Trading-Day Alpaca Paper Shadowing & Live TCA Calibration Evaluator.

    Evaluates 4 hard institutional promotion gates:
      1. `shadow_days >= 20`
      2. `empirical_slippage_bps <= max_allowed_tca_bps` (plus TCAModelV2 delta calibration)
      3. `ledger_drift_count == 0` and `risk_breach_count == 0`
      4. `hot_path_p99_ms < 150.0`

    Also computes daily post-close return attribution (`market_beta_contrib`,
    `sleeve_alpha_contrib`, `tca_drag_bps`) with a total return consistency check.
    Strictly read-only: never mutates journal or portfolio files.
    """

    def __init__(
        self,
        config: Optional[PaperShadowConfig] = None,
        *,
        desk_config: Optional[DeskV2Config] = None,
    ):
        self.desk_config = desk_config or load_desk_v2_config()
        if config is not None:
            self.config = config
        else:
            self.config = PaperShadowConfig(
                target_shadow_days=int(self.desk_config.soak_target_trading_days),
                max_allowed_tca_bps=float(self.desk_config.promotion_max_drift_bps),
            )

    def calibrate_tca(
        self,
        *,
        fills: Sequence[Dict[str, Any]] = (),
        drift_summaries: Sequence[Dict[str, Any]] = (),
        empirical_slippage_bps: Optional[float] = None,
        modeled_tca_bps: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Compare realized fill prices against decision-bar/benchmark assumptions and compute
        calibrated `TCAModelV2` slippage delta (`calibrated_tca_delta_bps`).
        """
        working_fills: List[Dict[str, Any]] = [dict(f) for f in fills if isinstance(f, dict)]
        if not working_fills and drift_summaries:
            for dr in drift_summaries:
                for pair in dr.get("pairs") or []:
                    if isinstance(pair, dict):
                        working_fills.append(dict(pair))

        slip_values: List[float] = []
        modeled_values: List[float] = []
        by_symbol: Dict[str, Dict[str, List[float]]] = {}

        for fill in working_fills:
            slip = _compute_fill_slippage_bps(fill)
            if slip is None:
                continue
            mod_bps = _estimate_modeled_tca_bps(
                fill,
                desk_cfg=self.desk_config,
                assumed_tca_bps=self.config.assumed_tca_bps,
            )
            slip_values.append(slip)
            modeled_values.append(mod_bps)
            sym = str(fill.get("symbol") or fill.get("ticker") or "UNKNOWN").strip().upper()
            bucket = by_symbol.setdefault(sym, {"empirical": [], "modeled": []})
            bucket["empirical"].append(slip)
            bucket["modeled"].append(mod_bps)

        sample_fills = len(slip_values)

        # Fallback to session-level drift summaries when per-fill pairs were not stored
        if sample_fills == 0 and drift_summaries:
            weighted_slip = 0.0
            total_paired = 0
            for dr in drift_summaries:
                paired = int(dr.get("paired_count", 0) or 0)
                if paired > 0:
                    s_bps = _first_finite_float(dr, ("mean_slippage_bps", "mean_abs_slippage_bps")) or 0.0
                    weighted_slip += s_bps * paired
                    total_paired += paired
            if total_paired > 0:
                sample_fills = total_paired
                slip_values = [weighted_slip / total_paired]

        if empirical_slippage_bps is not None:
            eff_emp_bps = round(float(empirical_slippage_bps), 4)
        elif slip_values:
            eff_emp_bps = round(float(np.mean(slip_values)), 4)
        else:
            eff_emp_bps = 0.0

        if modeled_tca_bps is not None:
            eff_mod_bps = round(float(modeled_tca_bps), 4)
        elif modeled_values:
            eff_mod_bps = round(float(np.mean(modeled_values)), 4)
        elif self.config.assumed_tca_bps is not None:
            eff_mod_bps = round(float(self.config.assumed_tca_bps), 4)
        else:
            eff_mod_bps = 0.0

        calibrated_delta_bps = round(eff_emp_bps - eff_mod_bps, 4)
        recommended_tca_bps = round(max(0.0, eff_mod_bps + calibrated_delta_bps), 4)
        mean_abs_bps = round(float(np.mean([abs(x) for x in slip_values])), 4) if slip_values else round(abs(eff_emp_bps), 4)
        p95_bps = round(float(np.percentile(slip_values, 95)), 4) if slip_values else eff_emp_bps
        within_budget = bool(eff_emp_bps <= float(self.config.max_allowed_tca_bps))

        if abs(calibrated_delta_bps) <= 1.0:
            action = "KEEP_MODEL"
        elif calibrated_delta_bps > 1.0:
            action = "INCREASE_TCA_BUFFER"
        else:
            action = "MODEL_CONSERVATIVE"

        per_symbol: Dict[str, Dict[str, Any]] = {}
        for sym, vals in sorted(by_symbol.items()):
            emp_s = round(float(np.mean(vals["empirical"])), 4)
            mod_s = round(float(np.mean(vals["modeled"])), 4)
            per_symbol[sym] = {
                "fills": len(vals["empirical"]),
                "empirical_slippage_bps": emp_s,
                "modeled_tca_bps": mod_s,
                "calibrated_tca_delta_bps": round(emp_s - mod_s, 4),
            }

        return {
            "model_version": "TCAModelV2",
            "sample_fills": sample_fills,
            "empirical_slippage_bps": eff_emp_bps,
            "modeled_tca_bps": eff_mod_bps,
            "calibrated_tca_delta_bps": calibrated_delta_bps,
            "recommended_tca_bps": recommended_tca_bps,
            "mean_abs_slippage_bps": mean_abs_bps,
            "p95_slippage_bps": p95_bps,
            "max_allowed_tca_bps": float(self.config.max_allowed_tca_bps),
            "within_budget": within_budget,
            "calibration_action": action,
            "per_symbol": per_symbol,
        }

    def compute_daily_attribution(
        self,
        *,
        daily_sessions: Optional[Sequence[Dict[str, Any]]] = None,
        closed_trades: Sequence[Dict[str, Any]] = (),
        shadow_trades: Sequence[Dict[str, Any]] = (),
        capital_base: float = 100_000.0,
    ) -> Dict[str, Any]:
        """
        Compute daily post-close return attribution with identity verification:
          total_return == market_beta_contrib + sleeve_alpha_contrib - (tca_drag_bps / 10000.0)
        """
        base = max(1.0, float(capital_base or 100_000.0))
        tol_bps = float(self.config.attribution_tolerance_bps)
        rows: List[Dict[str, Any]] = []

        if daily_sessions is not None:
            for idx, item in enumerate(daily_sessions):
                if not isinstance(item, dict):
                    continue
                day_str = str(item.get("date") or item.get("session_date") or f"day-{idx + 1:02d}").strip()
                beta = _first_finite_float(item, ("portfolio_beta", "beta"))
                if beta is None:
                    beta = float(self.config.default_portfolio_beta)
                bench_ret = _first_finite_float(item, ("benchmark_return", "market_return", "spy_return")) or 0.0

                tca_drag_bps = _first_finite_float(item, ("tca_drag_bps",))
                if tca_drag_bps is None:
                    tca_usd = _first_finite_float(item, ("tca_drag_usd", "total_tca_friction_usd"))
                    if tca_usd is not None:
                        tca_drag_bps = (tca_usd / base) * 10000.0

                total_ret = _first_finite_float(item, ("total_return", "portfolio_return", "net_return"))
                gross_ret = _first_finite_float(item, ("gross_return",))

                if tca_drag_bps is None:
                    if gross_ret is not None and total_ret is not None:
                        tca_drag_bps = (gross_ret - total_ret) * 10000.0
                    else:
                        tca_drag_bps = 0.0

                tca_drag_dec = float(tca_drag_bps) / 10000.0
                if total_ret is None:
                    if gross_ret is not None:
                        total_ret = gross_ret - tca_drag_dec
                    else:
                        total_ret = 0.0
                if gross_ret is None:
                    gross_ret = total_ret + tca_drag_dec

                beta_contrib = _first_finite_float(item, ("market_beta_contrib",))
                if beta_contrib is None:
                    beta_contrib = beta * bench_ret

                alpha_contrib = _first_finite_float(item, ("sleeve_alpha_contrib",))
                if alpha_contrib is None:
                    alpha_contrib = total_ret - beta_contrib + tca_drag_dec

                reconstructed = beta_contrib + alpha_contrib - tca_drag_dec
                residual_bps = (total_ret - reconstructed) * 10000.0
                consistent = abs(residual_bps) <= tol_bps

                rows.append({
                    "date": day_str,
                    "total_return": round(total_ret, 6),
                    "gross_return": round(gross_ret, 6),
                    "benchmark_return": round(bench_ret, 6),
                    "portfolio_beta": round(beta, 4),
                    "market_beta_contrib": round(beta_contrib, 6),
                    "sleeve_alpha_contrib": round(alpha_contrib, 6),
                    "tca_drag_bps": round(float(tca_drag_bps), 4),
                    "reconstructed_total_return": round(reconstructed, 6),
                    "residual_bps": round(residual_bps, 4),
                    "consistent": bool(consistent),
                })
        else:
            # Derive daily attribution from closed live & shadow executions grouped by close date
            by_day: Dict[str, Dict[str, float]] = {}
            combined = list(closed_trades) + [
                st
                for st in shadow_trades
                if isinstance(st, dict)
                and (
                    "CLOSE" in str(st.get("event") or st.get("status") or "").upper()
                    or st.get("net_realized_pnl") is not None
                    or st.get("realized_pnl") is not None
                )
            ]
            for tr in combined:
                if not isinstance(tr, dict):
                    continue
                day_str = str(tr.get("closed_at") or tr.get("timestamp") or "")[:10]
                if len(day_str) != 10:
                    continue
                net_pnl = _first_finite_float(tr, ("net_realized_pnl", "net_pnl", "realized_pnl")) or 0.0
                entry_tca = _first_finite_float(tr, ("entry_tca_friction_usd",)) or float(
                    (tr.get("entry_tca") or {}).get("total_friction_usd", 0.0) or 0.0
                )
                exit_tca = _first_finite_float(tr, ("exit_tca_friction_usd",)) or float(
                    (tr.get("exit_tca") or {}).get("total_friction_usd", 0.0) or 0.0
                )
                borrow = _first_finite_float(tr, ("borrow_cost", "accumulated_borrow_fees")) or 0.0
                tca_usd = entry_tca + exit_tca + borrow
                gross_pnl = _first_finite_float(tr, ("gross_realized_pnl", "gross_pnl"))
                if gross_pnl is None:
                    gross_pnl = net_pnl + tca_usd

                agg = by_day.setdefault(day_str, {"net_pnl": 0.0, "gross_pnl": 0.0, "tca_usd": 0.0})
                agg["net_pnl"] += net_pnl
                agg["gross_pnl"] += gross_pnl
                agg["tca_usd"] += tca_usd

            for day_str in sorted(by_day.keys()):
                agg = by_day[day_str]
                total_ret = agg["net_pnl"] / base
                tca_drag_bps = (agg["tca_usd"] / base) * 10000.0
                tca_drag_dec = tca_drag_bps / 10000.0
                gross_ret = total_ret + tca_drag_dec
                beta_contrib = 0.0
                alpha_contrib = total_ret - beta_contrib + tca_drag_dec
                reconstructed = beta_contrib + alpha_contrib - tca_drag_dec
                residual_bps = (total_ret - reconstructed) * 10000.0
                rows.append({
                    "date": day_str,
                    "total_return": round(total_ret, 6),
                    "gross_return": round(gross_ret, 6),
                    "benchmark_return": 0.0,
                    "portfolio_beta": round(float(self.config.default_portfolio_beta), 4),
                    "market_beta_contrib": round(beta_contrib, 6),
                    "sleeve_alpha_contrib": round(alpha_contrib, 6),
                    "tca_drag_bps": round(tca_drag_bps, 4),
                    "reconstructed_total_return": round(reconstructed, 6),
                    "residual_bps": round(residual_bps, 4),
                    "consistent": abs(residual_bps) <= tol_bps,
                })

        sum_total = sum(r["total_return"] for r in rows)
        sum_beta = sum(r["market_beta_contrib"] for r in rows)
        sum_alpha = sum(r["sleeve_alpha_contrib"] for r in rows)
        sum_tca_bps = sum(r["tca_drag_bps"] for r in rows)
        sum_reconstructed = sum_beta + sum_alpha - (sum_tca_bps / 10000.0)
        total_residual_bps = (sum_total - sum_reconstructed) * 10000.0
        all_consistent = all(r["consistent"] for r in rows) and (abs(total_residual_bps) <= tol_bps)

        return {
            "days": rows,
            "totals": {
                "days_attributed": len(rows),
                "total_return": round(sum_total, 6),
                "market_beta_contrib": round(sum_beta, 6),
                "sleeve_alpha_contrib": round(sum_alpha, 6),
                "tca_drag_bps": round(sum_tca_bps, 4),
                "reconstructed_total_return": round(sum_reconstructed, 6),
                "residual_bps": round(total_residual_bps, 4),
                "all_consistent": bool(all_consistent),
            },
            "consistency_ok": bool(all_consistent),
        }

    def _infer_hot_path_p99_ms(
        self,
        *,
        hot_path_p99_ms: Optional[float],
        latency_samples_ms: Optional[Sequence[float]],
        daemon_status: Optional[Dict[str, Any]],
        recent_logs: Sequence[Dict[str, Any]],
    ) -> Optional[float]:
        if hot_path_p99_ms is not None:
            return round(float(hot_path_p99_ms), 3)

        samples: List[float] = []
        if latency_samples_ms is not None:
            for val in latency_samples_ms:
                try:
                    f_val = float(val)
                    if math.isfinite(f_val) and f_val >= 0.0:
                        samples.append(f_val)
                except (TypeError, ValueError):
                    continue
        if samples:
            return round(float(np.percentile(samples, 99)), 3)

        if isinstance(daemon_status, dict):
            direct_p99 = _first_finite_float(daemon_status, ("hot_path_p99_ms", "p99_latency_ms"))
            if direct_p99 is not None and direct_p99 >= 0.0:
                return round(direct_p99, 3)
            raw_list = daemon_status.get("latency_samples_ms")
            if isinstance(raw_list, list):
                for val in raw_list:
                    try:
                        f_val = float(val)
                        if math.isfinite(f_val) and f_val >= 0.0:
                            samples.append(f_val)
                    except (TypeError, ValueError):
                        continue
            last_lat = _first_finite_float(daemon_status, ("last_latency_ms",))
            ticks = int(daemon_status.get("ticks", 0) or 0)
            daemon_mode = str(daemon_status.get("mode") or "").upper()
            if (
                last_lat is not None
                and last_lat >= 0.0
                and daemon_mode != "SLOW_SCAN"
                and (ticks > 0 or daemon_status.get("running"))
            ):
                samples.append(last_lat)

        for entry in recent_logs:
            if not isinstance(entry, dict):
                continue
            explicit_hot = _first_finite_float(entry, ("hot_path_ms", "fast_tick_ms"))
            if explicit_hot is not None and explicit_hot >= 0.0:
                samples.append(explicit_hot)
                continue
            entry_mode = str(entry.get("mode") or "").upper()
            is_slow_scan = (
                entry_mode == "SLOW_SCAN"
                or bool(entry.get("reasoning_audits"))
                or bool(entry.get("watchlist_summary"))
            )
            if is_slow_scan:
                continue
            lat = _first_finite_float(entry, ("latency_ms",))
            if lat is not None and lat >= 0.0:
                samples.append(lat)

        if not samples:
            return None
        return round(float(np.percentile(samples, 99)), 3)

    def _infer_ledger_drift_count(
        self,
        *,
        eod_audits: Sequence[Dict[str, Any]],
        drift_summaries: Sequence[Dict[str, Any]],
    ) -> int:
        drift_count = 0
        tol = float(self.config.recon_tolerance_usd)
        for aud in eod_audits:
            if not isinstance(aud, dict):
                continue
            if aud.get("has_recon_break"):
                drift_count += 1
                continue
            for r in aud.get("reconciliation") or []:
                if isinstance(r, dict) and r.get("available"):
                    diff = abs(float(r.get("recon_diff_usd", 0.0) or 0.0))
                    if not r.get("recon_ok", diff <= tol):
                        drift_count += 1

        for dr in drift_summaries:
            if not isinstance(dr, dict):
                continue
            explicit = dr.get("ledger_drift_count")
            if explicit is not None:
                drift_count += max(0, int(explicit))
            else:
                unpaired_m = max(0, int(dr.get("unpaired_meridian_count", 0) or 0))
                unpaired_a = max(0, int(dr.get("unpaired_alpaca_count", 0) or 0))
                drift_count += unpaired_m + unpaired_a
        return drift_count

    def _infer_risk_breach_count(
        self,
        *,
        portfolio_state: Dict[str, Any],
        blocked_trades: Sequence[Dict[str, Any]],
        auto_pilot_state: Optional[Dict[str, Any]],
        daemon_status: Optional[Dict[str, Any]],
    ) -> int:
        breaches = _count_duplicate_equity_lots(
            list(portfolio_state.get("positions") or []),
            blocked_trades,
        )
        for b in blocked_trades:
            if not isinstance(b, dict):
                continue
            rule = str(b.get("rule") or b.get("event") or "").upper()
            if rule in ("RISK_BREACH", "UNCONTAINED_CIRCUIT_BREAKER", "CIRCUIT_BREAKER_BREACH"):
                breaches += 1

        cb_state = (auto_pilot_state or {}).get("daily_circuit_breakers") or {}
        if isinstance(cb_state, dict) and cb_state.get("uncontained_failure"):
            breaches += 1

        if isinstance(daemon_status, dict) and daemon_status.get("risk_breach_count") is not None:
            breaches += max(0, int(daemon_status.get("risk_breach_count") or 0))
        return breaches

    def evaluate(
        self,
        *,
        journal_dir: Optional[os.PathLike[str] | str] = None,
        reports_dir: Optional[os.PathLike[str] | str] = None,
        portfolio_state: Optional[Dict[str, Any]] = None,
        drift_summaries: Optional[Sequence[Dict[str, Any]]] = None,
        eod_audits: Optional[Sequence[Dict[str, Any]]] = None,
        blocked_trades: Optional[Sequence[Dict[str, Any]]] = None,
        shadow_trades: Optional[Sequence[Dict[str, Any]]] = None,
        daemon_status: Optional[Dict[str, Any]] = None,
        recent_logs: Optional[Sequence[Dict[str, Any]]] = None,
        fills: Optional[Sequence[Dict[str, Any]]] = None,
        daily_sessions: Optional[Sequence[Dict[str, Any]]] = None,
        latency_samples_ms: Optional[Sequence[float]] = None,
        shadow_days: Optional[int] = None,
        empirical_slippage_bps: Optional[float] = None,
        modeled_tca_bps: Optional[float] = None,
        ledger_drift_count: Optional[int] = None,
        risk_breach_count: Optional[int] = None,
        hot_path_p99_ms: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Evaluate all 4 Phase 10A hard gates, live TCA calibration, and daily post-close attribution.
        Returns `"READY"` when all 4 gates pass, `"BLOCKED"` when any hard gate fails,
        or `"IN_PROGRESS"` while accumulating shadow days or pending telemetry with zero failures.
        """
        explicit_in_memory = (
            journal_dir is None
            and portfolio_state is None
            and (
                shadow_days is not None
                or daily_sessions is not None
                or fills is not None
                or empirical_slippage_bps is not None
                or ledger_drift_count is not None
                or risk_breach_count is not None
                or hot_path_p99_ms is not None
                or latency_samples_ms is not None
            )
        )

        j_dir = Path(journal_dir) if journal_dir is not None else DEFAULT_JOURNAL_DIR
        r_dir = Path(reports_dir) if reports_dir is not None else DEFAULT_REPORTS_DIR

        if explicit_in_memory:
            pf: Dict[str, Any] = {}
            drifts: List[Dict[str, Any]] = list(drift_summaries) if drift_summaries is not None else []
            audits: List[Dict[str, Any]] = list(eod_audits) if eod_audits is not None else []
            blocked: List[Dict[str, Any]] = list(blocked_trades) if blocked_trades is not None else []
            shadows: List[Dict[str, Any]] = list(shadow_trades) if shadow_trades is not None else []
            ap_state: Dict[str, Any] = {}
            eff_daemon: Dict[str, Any] = dict(daemon_status) if isinstance(daemon_status, dict) else {}
            eff_logs: List[Dict[str, Any]] = list(recent_logs) if recent_logs is not None else []
        else:
            pf = portfolio_state if portfolio_state is not None else load_portfolio_state(journal_dir=j_dir)
            drifts = list(drift_summaries) if drift_summaries is not None else load_drift_summaries(journal_dir=j_dir, limit=60)
            audits = list(eod_audits) if eod_audits is not None else _load_eod_audit_files(r_dir, limit=60)
            blocked = list(blocked_trades) if blocked_trades is not None else load_blocked_trades_log(journal_dir=j_dir, limit=500)
            shadows = list(shadow_trades) if shadow_trades is not None else load_shadow_trades(journal_dir=j_dir, limit=500)
            ap_snap = load_auto_pilot_snapshot(journal_dir=j_dir, log_limit=200)
            ap_state = dict(ap_snap.get("state") or {})
            eff_daemon = (
                dict(daemon_status)
                if isinstance(daemon_status, dict)
                else dict(ap_snap.get("daemon_status") or {})
            )
            eff_logs = list(recent_logs) if recent_logs is not None else list(ap_snap.get("recent_logs") or [])

        closed_trades = list(pf.get("closed_trades") or [])
        init_cash = max(1.0, float(pf.get("initial_cash", 100_000.0) or 100_000.0))

        # 1. Shadow days count
        if shadow_days is not None:
            eff_shadow_days = max(0, int(shadow_days))
        else:
            session_dates: set[str] = set()
            for item in daily_sessions or ():
                if isinstance(item, dict):
                    d = str(item.get("date") or item.get("session_date") or "").strip()
                    if d:
                        session_dates.add(d)
            for aud in audits:
                d = str(aud.get("report_date") or "").strip()
                if d:
                    session_dates.add(d)
            for dr in drifts:
                d = str(dr.get("session_date") or "").strip()
                if d:
                    session_dates.add(d)
            for ct in closed_trades:
                d = str(ct.get("closed_at") or ct.get("timestamp") or "")[:10]
                if len(d) == 10:
                    session_dates.add(d)
            for st in shadows:
                d = str(st.get("closed_at") or st.get("timestamp") or "")[:10]
                if len(d) == 10:
                    session_dates.add(d)
            eff_shadow_days = len(session_dates)

        # 2. Live TCA calibration (compare realized fills vs decision-bar/TCAModelV2 assumptions)
        calibration_fills: Sequence[Dict[str, Any]] = fills if fills is not None else shadows
        tca_calibration = self.calibrate_tca(
            fills=calibration_fills,
            drift_summaries=drifts,
            empirical_slippage_bps=empirical_slippage_bps,
            modeled_tca_bps=modeled_tca_bps,
        )
        eff_emp_slippage_bps = float(tca_calibration["empirical_slippage_bps"])

        # 3. Ledger drift & risk breach counts
        eff_ledger_drift = (
            max(0, int(ledger_drift_count))
            if ledger_drift_count is not None
            else self._infer_ledger_drift_count(eod_audits=audits, drift_summaries=drifts)
        )
        eff_risk_breaches = (
            max(0, int(risk_breach_count))
            if risk_breach_count is not None
            else self._infer_risk_breach_count(
                portfolio_state=pf,
                blocked_trades=blocked,
                auto_pilot_state=ap_state,
                daemon_status=eff_daemon,
            )
        )

        # 4. Hot-path p99 latency
        eff_p99_ms = self._infer_hot_path_p99_ms(
            hot_path_p99_ms=hot_path_p99_ms,
            latency_samples_ms=latency_samples_ms,
            daemon_status=eff_daemon,
            recent_logs=eff_logs,
        )

        # 5. Daily post-close return attribution
        daily_attribution = self.compute_daily_attribution(
            daily_sessions=daily_sessions,
            closed_trades=closed_trades,
            shadow_trades=shadows,
            capital_base=init_cash,
        )

        # Evaluate 4 hard gates
        target_days = int(self.config.target_shadow_days)
        max_tca_bps = float(self.config.max_allowed_tca_bps)
        max_p99_ms = float(self.config.max_hot_path_p99_ms)

        g1_status = "PASS" if eff_shadow_days >= target_days else "PENDING"
        g2_status = "PASS" if eff_emp_slippage_bps <= max_tca_bps else "FAIL"
        g3_ok = (
            eff_ledger_drift <= int(self.config.max_ledger_drift_count)
            and eff_risk_breaches <= int(self.config.max_risk_breach_count)
        )
        g3_status = "PASS" if g3_ok else "FAIL"

        if eff_p99_ms is None:
            g4_status = "PENDING"
            g4_obs = "No latency telemetry"
            g4_detail = "Awaiting fast risk daemon / hot-path latency samples."
        elif eff_p99_ms < max_p99_ms:
            g4_status = "PASS"
            g4_obs = f"{eff_p99_ms:.2f} ms"
            g4_detail = f"Hot-path p99 latency strictly below {max_p99_ms:.1f} ms SLA."
        else:
            g4_status = "FAIL"
            g4_obs = f"{eff_p99_ms:.2f} ms"
            g4_detail = f"Hot-path p99 latency >= {max_p99_ms:.1f} ms SLA breach."

        gates: List[Dict[str, Any]] = [
            {
                "gate_id": "shadow_days",
                "Gate": "20-Day Paper Shadow Window",
                "Status": g1_status,
                "passed": g1_status == "PASS",
                "Observed": f"{eff_shadow_days} / {target_days} days",
                "Threshold": f">= {target_days} trading days",
                "Detail": (
                    "20-trading-day shadow window satisfied."
                    if g1_status == "PASS"
                    else f"Accumulating shadow sessions ({target_days - eff_shadow_days} day(s) remaining)."
                ),
            },
            {
                "gate_id": "tca_calibration",
                "Gate": "Empirical Slippage & TCA Calibration",
                "Status": g2_status,
                "passed": g2_status == "PASS",
                "Observed": (
                    f"{eff_emp_slippage_bps:.2f} bps "
                    f"(delta {tca_calibration['calibrated_tca_delta_bps']:+.2f} bps vs TCAModelV2)"
                ),
                "Threshold": f"<= {max_tca_bps:.1f} bps",
                "Detail": (
                    f"Realized slippage within budget; action={tca_calibration['calibration_action']}."
                    if g2_status == "PASS"
                    else f"Empirical slippage {eff_emp_slippage_bps:.2f} bps exceeds {max_tca_bps:.1f} bps cap."
                ),
            },
            {
                "gate_id": "ledger_and_risk_integrity",
                "Gate": "Zero Ledger Drift & Risk Breaches",
                "Status": g3_status,
                "passed": g3_status == "PASS",
                "Observed": f"{eff_ledger_drift} drift, {eff_risk_breaches} risk breaches",
                "Threshold": (
                    f"ledger_drift <= {self.config.max_ledger_drift_count} & "
                    f"risk_breaches <= {self.config.max_risk_breach_count}"
                ),
                "Detail": (
                    "Zero ledger drift and zero uncontained risk breaches."
                    if g3_status == "PASS"
                    else "Ledger drift or risk breach detected; promotion blocked."
                ),
            },
            {
                "gate_id": "hot_path_latency",
                "Gate": "Hot-Path Latency SLA",
                "Status": g4_status,
                "passed": g4_status == "PASS",
                "Observed": g4_obs,
                "Threshold": f"< {max_p99_ms:.1f} ms",
                "Detail": g4_detail,
            },
        ]

        gate_statuses = {g["Status"] for g in gates}
        if "FAIL" in gate_statuses:
            overall_status = "BLOCKED"
        elif gate_statuses == {"PASS"}:
            overall_status = "READY"
        else:
            overall_status = "IN_PROGRESS"

        totals = daily_attribution["totals"]
        return {
            "available": True,
            "status": overall_status,
            "all_gates_passed": overall_status == "READY",
            "shadow_days": eff_shadow_days,
            "target_shadow_days": target_days,
            "gates": gates,
            "tca_calibration": tca_calibration,
            "daily_attribution": daily_attribution,
            "summary": {
                "shadow_days": eff_shadow_days,
                "target_shadow_days": target_days,
                "empirical_slippage_bps": eff_emp_slippage_bps,
                "modeled_tca_bps": float(tca_calibration["modeled_tca_bps"]),
                "calibrated_tca_delta_bps": float(tca_calibration["calibrated_tca_delta_bps"]),
                "max_allowed_tca_bps": max_tca_bps,
                "ledger_drift_count": eff_ledger_drift,
                "risk_breach_count": eff_risk_breaches,
                "hot_path_p99_ms": eff_p99_ms,
                "max_hot_path_p99_ms": max_p99_ms,
                "attribution_consistent": bool(daily_attribution["consistency_ok"]),
                "days_attributed": int(totals["days_attributed"]),
                "total_attributed_return": float(totals["total_return"]),
                "total_beta_contrib": float(totals["market_beta_contrib"]),
                "total_alpha_contrib": float(totals["sleeve_alpha_contrib"]),
                "total_tca_drag_bps": float(totals["tca_drag_bps"]),
            },
            "evaluated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }


def render_paper_shadow_markdown(
    evaluation: Dict[str, Any],
    *,
    legacy_scorecard: Optional[Dict[str, Any]] = None,
    daemon_status: Optional[Dict[str, Any]] = None,
    portfolio_source: str = "local_journal",
) -> str:
    """Render a structured institutional Markdown report for a Phase 10A paper shadow audit."""
    status = str(evaluation.get("status") or "IN_PROGRESS")
    summary = evaluation.get("summary") or {}
    tca = evaluation.get("tca_calibration") or {}
    attrib = evaluation.get("daily_attribution") or {}
    totals = attrib.get("totals") or {}
    days = attrib.get("days") or []

    p99_val = summary.get("hot_path_p99_ms")
    p99_disp = f"{float(p99_val):.2f} ms" if p99_val is not None else "N/A (awaiting samples)"

    lines: List[str] = [
        "# Meridian Phase 10A — 20-Day Paper Shadow & Live TCA Scorecard",
        "",
        f"- **Evaluated At (UTC):** `{evaluation.get('evaluated_at', '')}`",
        f"- **Promotion Status:** **`{status}`** (`all_gates_passed={bool(evaluation.get('all_gates_passed'))}`)",
        f"- **Shadow Progress:** `{summary.get('shadow_days', 0)} / {summary.get('target_shadow_days', 20)}` trading days",
        f"- **Audit Mode:** Strictly read-only (`portfolio_source={portfolio_source}`, `journal/paper_portfolio.json` untouched)",
        "",
        "## 1. Hard Promotion Gates (4-Gate Scorecard)",
        "",
        "| Gate | Status | Observed | Threshold | Detail |",
        "| :--- | :---: | :--- | :--- | :--- |",
    ]
    for g in evaluation.get("gates") or []:
        lines.append(
            f"| {g.get('Gate', '')} | **{g.get('Status', '')}** | {g.get('Observed', '')} "
            f"| {g.get('Threshold', '')} | {g.get('Detail', '')} |"
        )

    lines.extend([
        "",
        "## 2. Live TCA Calibration (`TCAModelV2`)",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Sample Fills | {int(tca.get('sample_fills', 0) or 0)} |",
        f"| Empirical Slippage (bps) | {float(tca.get('empirical_slippage_bps', 0.0) or 0.0):.2f} |",
        f"| Modeled `TCAModelV2` (bps) | {float(tca.get('modeled_tca_bps', 0.0) or 0.0):.2f} |",
        f"| Calibrated Delta (bps) | {float(tca.get('calibrated_tca_delta_bps', 0.0) or 0.0):+.2f} |",
        f"| Recommended TCA Setting (bps) | {float(tca.get('recommended_tca_bps', 0.0) or 0.0):.2f} |",
        f"| Max Allowed TCA Cap (bps) | {float(tca.get('max_allowed_tca_bps', 25.0) or 25.0):.2f} |",
        f"| P95 Fill Slippage (bps) | {float(tca.get('p95_slippage_bps', 0.0) or 0.0):.2f} |",
        f"| Calibration Action | `{tca.get('calibration_action', 'KEEP_MODEL')}` |",
    ])

    per_symbol = tca.get("per_symbol") or {}
    if per_symbol:
        lines.extend([
            "",
            "### Per-Symbol TCA Breakdown",
            "",
            "| Symbol | Fills | Empirical (bps) | Modeled (bps) | Delta (bps) |",
            "| :--- | ---: | ---: | ---: | ---: |",
        ])
        for sym, row in sorted(per_symbol.items()):
            lines.append(
                f"| `{sym}` | {int(row.get('fills', 0))} "
                f"| {float(row.get('empirical_slippage_bps', 0.0)):.2f} "
                f"| {float(row.get('modeled_tca_bps', 0.0)):.2f} "
                f"| {float(row.get('calibrated_tca_delta_bps', 0.0)):+.2f} |"
            )

    lines.extend([
        "",
        "## 3. Daily Post-Close Return Attribution",
        "",
        f"- **Attributed Sessions:** `{int(totals.get('days_attributed', 0) or 0)}`",
        f"- **Total Return:** `{float(totals.get('total_return', 0.0) or 0.0) * 100.0:+.4f}%`",
        f"- **Market Beta Contribution:** `{float(totals.get('market_beta_contrib', 0.0) or 0.0) * 100.0:+.4f}%`",
        f"- **Sleeve Alpha Contribution:** `{float(totals.get('sleeve_alpha_contrib', 0.0) or 0.0) * 100.0:+.4f}%`",
        f"- **Total TCA Drag:** `{float(totals.get('tca_drag_bps', 0.0) or 0.0):.2f} bps`",
        f"- **Identity Consistency Check:** `{'PASS' if attrib.get('consistency_ok', True) else 'FAIL'}` "
        f"(residual `{float(totals.get('residual_bps', 0.0) or 0.0):+.4f} bps`)",
    ])

    if days:
        lines.extend([
            "",
            "| Date | Total Ret | Beta Contrib | Sleeve Alpha | TCA Drag (bps) | Residual (bps) | Consistent |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | :---: |",
        ])
        for d in days[-25:]:
            lines.append(
                f"| {d.get('date', '')} | {float(d.get('total_return', 0.0)) * 100.0:+.4f}% "
                f"| {float(d.get('market_beta_contrib', 0.0)) * 100.0:+.4f}% "
                f"| {float(d.get('sleeve_alpha_contrib', 0.0)) * 100.0:+.4f}% "
                f"| {float(d.get('tca_drag_bps', 0.0)):.2f} "
                f"| {float(d.get('residual_bps', 0.0)):+.4f} "
                f"| {'PASS' if d.get('consistent') else 'FAIL'} |"
            )
    else:
        lines.append("")
        lines.append("_No closed post-close sessions recorded yet in the shadow window._")

    lines.extend([
        "",
        "## 4. Runtime Telemetry & Legacy Desk V2 Snapshot",
        "",
        f"- **Hot-Path P99 Latency:** `{p99_disp}` (SLA `< {float(summary.get('max_hot_path_p99_ms', 150.0)):.1f} ms`)",
        f"- **Ledger Drift Count:** `{int(summary.get('ledger_drift_count', 0) or 0)}`",
        f"- **Risk Breach Count:** `{int(summary.get('risk_breach_count', 0) or 0)}`",
    ])
    if isinstance(daemon_status, dict):
        lines.append(
            f"- **Fast Risk Daemon:** `running={bool(daemon_status.get('running', False))}`, "
            f"`ticks={int(daemon_status.get('ticks', 0) or 0)}`"
        )
    if isinstance(legacy_scorecard, dict):
        lines.append(
            f"- **Legacy 6-Gate Soak Scorecard:** `{legacy_scorecard.get('status', 'NOT_EVALUATED')}` "
            f"(`{legacy_scorecard.get('trading_days_completed', 0)}/{legacy_scorecard.get('target_trading_days', 20)}` days)"
        )
    lines.append("")
    return "\n".join(lines)
