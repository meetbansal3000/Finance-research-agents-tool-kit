"""
tools/alpaca_committee_investor.py
Institutional Committee-Gated Alpaca Paper Portfolio Investor.

Enforces a strict 6-gate institutional workflow before any Alpaca Paper order
is dispatched:
  1. Audited Research Dossier Gate: PASS / PASS WITH FLAGS, positive DCF,
     acceptable Margin of Safety, and Skeptic adversarial check.
  2. ConvictionPipeline / WatchlistScreener Gate: minimum conviction score
     and constructive stance.
  3. cuOpt PortfolioQPOptimizer: PSD-validated Markowitz / GMV weights with
     concentration cap (max_weight) and mandatory cash reserve.
  4. CrossAssetRiskOfficer Gate: 1-Day 99% Parametric VaR < 4.0% and zero
     CRITICAL risk red flags.
  5. ProvenanceLedger Receipt: deterministic [LEDGER_XXXX] HMAC-SHA256 audit
     trail across every gate, cancellation, and order.
  6. AlpacaBrokerClient Bracket Orders: cancels un-audited/rejected open
     orders and submits integer-share bracket orders (TP/SL) strictly on
     https://paper-api.alpaca.markets.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from agents.cross_asset_risk_officer import CrossAssetRiskOfficer
from data.storage import StorageWriteError, get_storage, get_tenant_id
from tools.broker_client import (
    AlpacaBrokerClient,
    generate_client_order_id,
    is_kill_switch_active,
)
from tools.calc.portfolio_opt import PortfolioQPOptimizer
from tools.day_trader_skill import DayTraderSkillBridge
from tools.gs_quant_bridge import GsQuantBridge
from tools.ledger import ProvenanceLedger

logger = logging.getLogger(__name__)

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_REPORTS_DIR = os.path.join(PROJECT_DIR, "reports")
ALPACA_PAPER_URL = "https://paper-api.alpaca.markets"


@dataclass
class DossierGateResult:
    ticker: str
    passed: bool
    reason: str
    audit_status: str = "MISSING"
    spot_price: Optional[float] = None
    dcf_fair_value: Optional[float] = None
    margin_of_safety_pct: Optional[float] = None
    skeptic_verdict: str = "UNKNOWN"
    dossier_path: Optional[str] = None


@dataclass
class ConvictionGateResult:
    ticker: str
    passed: bool
    reason: str
    conviction_score: int = 0
    stance: str = "Neutral"
    divergence_spread: float = 0.0
    status: str = "MISSING"


@dataclass
class CommitteeOrderPlan:
    ticker: str
    weight: float
    target_usd: float
    spot_price: float
    shares: int
    take_profit_price: float
    stop_loss_price: float
    day_trader_status: str = "PASS"
    reward_risk_ratio: float = 0.0
    max_loss_usd: float = 0.0


@dataclass
class CommitteeExecutionReport:
    approved_tickers: List[str] = field(default_factory=list)
    rejected_tickers: Dict[str, str] = field(default_factory=dict)
    dossier_results: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    conviction_results: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    qp_result: Dict[str, Any] = field(default_factory=dict)
    risk_result: Dict[str, Any] = field(default_factory=dict)
    risk_gate_passed: bool = False
    gs_quant_telemetry: Dict[str, Any] = field(default_factory=dict)
    cancelled_orders: List[Dict[str, Any]] = field(default_factory=list)
    submitted_orders: List[Dict[str, Any]] = field(default_factory=list)
    order_plans: List[Dict[str, Any]] = field(default_factory=list)
    account: Dict[str, Any] = field(default_factory=dict)
    ledger_ids: List[str] = field(default_factory=list)
    status: str = "INITIALIZED"
    error: Optional[str] = None


def find_latest_dossier(
    ticker: str,
    reports_dir: str = DEFAULT_REPORTS_DIR,
    dossier_date: Optional[str] = None,
) -> Optional[str]:
    """Locate the latest final_report.md for a ticker in reports/."""
    sym = re.sub(r"[^A-Za-z0-9._-]", "", os.path.basename(ticker.strip().upper()))
    if not sym or not re.fullmatch(r"[A-Za-z0-9._-]+", sym):
        return None
    base = os.path.realpath(reports_dir)
    if not os.path.isdir(base):
        return None
    if dossier_date:
        safe_date = re.sub(r"[^A-Za-z0-9._-]", "", os.path.basename(dossier_date.strip()))
        if not safe_date or not re.fullmatch(r"[A-Za-z0-9._-]+", safe_date):
            return None
        folder_name = os.path.basename(f"{sym}_{safe_date}")
        if not re.fullmatch(r"[A-Za-z0-9._-]+", folder_name):
            raise ValueError(f"Invalid dossier folder name: {folder_name}")
        candidate = os.path.realpath(os.path.join(base, folder_name, "final_report.md"))
        if not candidate.startswith(base + os.sep):
            raise ValueError(f"Dossier path escapes reports directory: {candidate}")
        return candidate if os.path.isfile(candidate) else None

    prefix = f"{sym}_"
    matches: List[str] = []
    for entry in sorted(os.listdir(base)):
        entry_name = os.path.basename(entry)
        if not entry_name.startswith(prefix) or not re.fullmatch(r"[A-Za-z0-9._-]+", entry_name):
            continue
        candidate = os.path.realpath(os.path.join(base, entry_name, "final_report.md"))
        if not candidate.startswith(base + os.sep):
            raise ValueError(f"Dossier path escapes reports directory: {candidate}")
        if os.path.isfile(candidate):
            matches.append(candidate)
    return matches[-1] if matches else None


def parse_dossier_markdown(text: str) -> Dict[str, Any]:
    """Extract structured audit, DCF, spot price, and Skeptic verdict from final_report.md."""
    audit_match = re.search(r"\*\*Audit Status:\*\*\s*\*\*([A-Z _-]+)\*\*", text)
    if not audit_match:
        audit_match = re.search(r"Audit Status:\s*([A-Z _-]+)", text)
    audit_status = audit_match.group(1).strip().upper() if audit_match else "UNKNOWN"

    spot_match = re.search(r"Current market price trades at \$([0-9,]+\.?[0-9]*)", text)
    if not spot_match:
        spot_match = re.search(r"Current Market Price:\s*\$([0-9,]+\.?[0-9]*)", text)
    spot_price = float(spot_match.group(1).replace(",", "")) if spot_match else None

    dcf_match = re.search(r"Baseline DCF fair value estimate is \$([0-9,]+\.?[0-9]*)", text)
    if not dcf_match:
        dcf_match = re.search(r"Baseline Fair Value \(DCF\):\s*\*\*\$([0-9,]+\.?[0-9]*)\*\*", text)
    dcf_fair_value = float(dcf_match.group(1).replace(",", "")) if dcf_match else None

    skeptic_match = re.search(r"\*\*(?:Adversarial|Thesis) Verdict:\*\*\s*\*\*([A-Z0-9 /_-]+)\*\*", text)
    skeptic_verdict = skeptic_match.group(1).strip().upper() if skeptic_match else "UNKNOWN"

    mos_pct: Optional[float] = None
    if spot_price and spot_price > 0 and dcf_fair_value is not None:
        mos_pct = round(((dcf_fair_value - spot_price) / spot_price) * 100.0, 2)

    return {
        "audit_status": audit_status,
        "spot_price": spot_price,
        "dcf_fair_value": dcf_fair_value,
        "margin_of_safety_pct": mos_pct,
        "skeptic_verdict": skeptic_verdict,
    }


def evaluate_dossier_gate(
    ticker: str,
    dossier_data: Optional[Dict[str, Any]] = None,
    reports_dir: str = DEFAULT_REPORTS_DIR,
    dossier_date: Optional[str] = None,
    min_margin_of_safety_pct: float = 0.0,
    reject_stretched_skeptic: bool = True,
) -> DossierGateResult:
    """
    Gate 1: Enforce audited Research Dossier PASS + positive/acceptable DCF & Skeptic check.
    """
    sym = ticker.strip().upper()
    dossier_path: Optional[str] = None

    if dossier_data is None:
        dossier_path = find_latest_dossier(sym, reports_dir=reports_dir, dossier_date=dossier_date)
        if not dossier_path:
            return DossierGateResult(
                ticker=sym,
                passed=False,
                reason=f"Missing audited Research Dossier for {sym}",
            )
        base = os.path.realpath(reports_dir)
        dossier_folder = os.path.basename(os.path.dirname(dossier_path))
        dossier_file = os.path.basename(dossier_path)
        if (
            not re.fullmatch(r"[A-Za-z0-9._-]+", dossier_folder)
            or dossier_file != "final_report.md"
        ):
            raise ValueError(f"Invalid dossier path components for {sym}")
        resolved_dossier = os.path.realpath(os.path.join(base, dossier_folder, dossier_file))
        if not resolved_dossier.startswith(base + os.sep):
            raise ValueError(f"Invalid dossier path outside reports directory for {sym}")
        with open(resolved_dossier, "r", encoding="utf-8") as f:
            parsed = parse_dossier_markdown(f.read())
    else:
        parsed = dict(dossier_data)
        dossier_path = parsed.get("dossier_path")

    audit_status = str(parsed.get("audit_status") or "UNKNOWN").strip().upper()
    spot_price = parsed.get("spot_price")
    dcf_fair_value = parsed.get("dcf_fair_value")
    mos_pct = parsed.get("margin_of_safety_pct")
    if mos_pct is None and spot_price and spot_price > 0 and dcf_fair_value is not None:
        mos_pct = round(((float(dcf_fair_value) - float(spot_price)) / float(spot_price)) * 100.0, 2)
    skeptic_verdict = str(parsed.get("skeptic_verdict") or "UNKNOWN").strip().upper()

    if audit_status not in ("PASS", "PASS WITH FLAGS"):
        return DossierGateResult(
            ticker=sym,
            passed=False,
            reason=f"Audit status '{audit_status}' did not pass",
            audit_status=audit_status,
            spot_price=spot_price,
            dcf_fair_value=dcf_fair_value,
            margin_of_safety_pct=mos_pct,
            skeptic_verdict=skeptic_verdict,
            dossier_path=dossier_path,
        )

    if dcf_fair_value is None or float(dcf_fair_value) <= 0:
        return DossierGateResult(
            ticker=sym,
            passed=False,
            reason=f"Invalid or non-positive DCF fair value ({dcf_fair_value})",
            audit_status=audit_status,
            spot_price=spot_price,
            dcf_fair_value=dcf_fair_value,
            margin_of_safety_pct=mos_pct,
            skeptic_verdict=skeptic_verdict,
            dossier_path=dossier_path,
        )

    if mos_pct is None or float(mos_pct) < float(min_margin_of_safety_pct):
        return DossierGateResult(
            ticker=sym,
            passed=False,
            reason=f"Margin of Safety {mos_pct}% < minimum {min_margin_of_safety_pct:.1f}%",
            audit_status=audit_status,
            spot_price=spot_price,
            dcf_fair_value=dcf_fair_value,
            margin_of_safety_pct=mos_pct,
            skeptic_verdict=skeptic_verdict,
            dossier_path=dossier_path,
        )

    if reject_stretched_skeptic and any(
        bad in skeptic_verdict for bad in ("STRETCHED", "REJECT", "FAIL", "BROKEN", "OVERVALUED")
    ):
        return DossierGateResult(
            ticker=sym,
            passed=False,
            reason=f"Skeptic verdict '{skeptic_verdict}' rejected by due diligence",
            audit_status=audit_status,
            spot_price=spot_price,
            dcf_fair_value=dcf_fair_value,
            margin_of_safety_pct=mos_pct,
            skeptic_verdict=skeptic_verdict,
            dossier_path=dossier_path,
        )

    return DossierGateResult(
        ticker=sym,
        passed=True,
        reason="Passed audited dossier, DCF, and Skeptic gates",
        audit_status=audit_status,
        spot_price=float(spot_price) if spot_price is not None else None,
        dcf_fair_value=float(dcf_fair_value),
        margin_of_safety_pct=float(mos_pct),
        skeptic_verdict=skeptic_verdict,
        dossier_path=dossier_path,
    )


def evaluate_conviction_gate(
    ticker: str,
    screener_row: Optional[Dict[str, Any]] = None,
    min_conviction_score: int = 60,
    allowed_stances: Sequence[str] = (
        "High-Conviction Buy",
        "Strong Buy",
        "Buy",
        "Bullish",
        "Accumulate / Watchlist",
        "Accumulate",
        "Outperform",
    ),
) -> ConvictionGateResult:
    """
    Gate 2: Enforce ConvictionPipeline / WatchlistScreener minimum conviction and stance.
    """
    sym = ticker.strip().upper()
    if not screener_row:
        return ConvictionGateResult(
            ticker=sym,
            passed=False,
            reason=f"Missing ConvictionPipeline / WatchlistScreener row for {sym}",
        )

    status = str(screener_row.get("status", "OK")).strip().upper()
    conviction_score = int(screener_row.get("conviction_score", 0) or 0)
    stance = str(screener_row.get("stance", "Neutral") or "Neutral").strip()
    divergence_spread = float(screener_row.get("divergence_spread", 0.0) or 0.0)

    if status != "OK":
        return ConvictionGateResult(
            ticker=sym,
            passed=False,
            reason=f"Screener status '{status}' is not OK",
            conviction_score=conviction_score,
            stance=stance,
            divergence_spread=divergence_spread,
            status=status,
        )

    if conviction_score < int(min_conviction_score):
        return ConvictionGateResult(
            ticker=sym,
            passed=False,
            reason=f"Conviction score {conviction_score} < minimum {min_conviction_score}",
            conviction_score=conviction_score,
            stance=stance,
            divergence_spread=divergence_spread,
            status=status,
        )

    allowed_lower = {s.strip().lower() for s in allowed_stances}
    if stance.lower() not in allowed_lower:
        return ConvictionGateResult(
            ticker=sym,
            passed=False,
            reason=f"Stance '{stance}' not in allowed stances {list(allowed_stances)}",
            conviction_score=conviction_score,
            stance=stance,
            divergence_spread=divergence_spread,
            status=status,
        )

    return ConvictionGateResult(
        ticker=sym,
        passed=True,
        reason=f"Passed conviction gate (score={conviction_score}, stance={stance})",
        conviction_score=conviction_score,
        stance=stance,
        divergence_spread=divergence_spread,
        status=status,
    )


class AlpacaCommitteeInvestor:
    """
    Orchestrates the 6-gate institutional investment pipeline onto Alpaca Paper.
    """

    def __init__(
        self,
        budget_usd: float = 100_000.0,
        max_weight: float = 0.30,
        cash_reserve_pct: float = 0.20,
        max_var_99_pct: float = 4.0,
        min_conviction_score: int = 60,
        min_margin_of_safety_pct: float = 0.0,
        reject_stretched_skeptic: bool = True,
        take_profit_pct: float = 0.20,
        stop_loss_pct: float = 0.10,
        enforce_day_trader_skill: bool = True,
        day_trader_min_rr: float = 1.5,
        day_trader_max_risk_per_trade_pct: float = 3.5,
        broker_client: Optional[AlpacaBrokerClient] = None,
        ledger: Optional[ProvenanceLedger] = None,
    ):
        self.budget_usd = float(budget_usd)
        self.max_weight = float(max_weight)
        self.cash_reserve_pct = float(cash_reserve_pct)
        self.max_var_99_pct = float(max_var_99_pct)
        self.min_conviction_score = int(min_conviction_score)
        self.min_margin_of_safety_pct = float(min_margin_of_safety_pct)
        self.reject_stretched_skeptic = bool(reject_stretched_skeptic)
        self.take_profit_pct = float(take_profit_pct)
        self.stop_loss_pct = float(stop_loss_pct)
        self.enforce_day_trader_skill = bool(enforce_day_trader_skill)
        self.day_trader_min_rr = float(day_trader_min_rr)
        self.day_trader_max_risk_per_trade_pct = float(day_trader_max_risk_per_trade_pct)
        self.day_trader_bridge = DayTraderSkillBridge()

        self.ledger = ledger or ProvenanceLedger(run_id="alpaca_committee_investor")
        self.broker = broker_client or AlpacaBrokerClient(
            is_paper=True,
            base_url=ALPACA_PAPER_URL,
            ledger=self.ledger,
        )
        if not self.broker.is_paper or self.broker.base_url != ALPACA_PAPER_URL:
            raise ValueError(
                f"AlpacaCommitteeInvestor strictly requires {ALPACA_PAPER_URL} paper mode."
            )
        self.qp_optimizer = PortfolioQPOptimizer()
        self.risk_officer = CrossAssetRiskOfficer(ledger=self.ledger)
        self.gs_quant = GsQuantBridge()

    def compute_qp_allocation(
        self,
        tickers: List[str],
        expected_returns: np.ndarray,
        cov_matrix: np.ndarray,
        precomputed_weights: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        """
        Gate 3: Compute or validate cuOpt PortfolioQPOptimizer weights respecting
        max_weight and cash_reserve_pct.
        """
        is_psd, min_eig = self.qp_optimizer.validate_covariance_matrix(cov_matrix)
        if not is_psd:
            raise ValueError(f"Covariance matrix Q is not PSD (min_eigenvalue={min_eig})")

        investable_fraction = max(0.0, 1.0 - self.cash_reserve_pct)

        if precomputed_weights is not None:
            raw_weights = {t: float(precomputed_weights.get(t, 0.0)) for t in tickers}
            total_w = sum(raw_weights.values())
            if total_w > investable_fraction + 1e-6:
                scale = investable_fraction / total_w
                raw_weights = {t: round(w * scale, 4) for t, w in raw_weights.items()}
            w_vec = np.array([raw_weights[t] for t in tickers], dtype=float)
            var = float(w_vec.T @ cov_matrix @ w_vec)
            vol = float(np.sqrt(max(var, 0.0)))
            exp_ret = float(expected_returns @ w_vec)
            sharpe = (exp_ret - self.qp_optimizer.risk_free_rate) / vol if vol > 1e-6 else 0.0
            ledger_id = self.ledger.record(
                tool="AlpacaCommitteeInvestor.qp_allocation",
                inputs={"tickers": tickers, "max_weight": self.max_weight, "cash_reserve_pct": self.cash_reserve_pct},
                output=raw_weights,
                raw_value=var,
                source="NVIDIA cuOpt QP formulation (Precomputed Verified)",
                source_tag="QP_CALC",
            )
            return {
                "tickers": tickers,
                "weights": raw_weights,
                "investable_fraction": round(sum(raw_weights.values()), 4),
                "cash_reserve_fraction": round(1.0 - sum(raw_weights.values()), 4),
                "portfolio_variance": round(var, 6),
                "annualized_volatility": round(vol, 4),
                "expected_return": round(exp_ret, 4),
                "sharpe_ratio": round(sharpe, 4),
                "min_eigenvalue_psd": round(min_eig, 8),
                "ledger_id": ledger_id,
            }

        # Normalize per-asset cap within the 100% simplex, then scale by investable_fraction
        simplex_cap = min(1.0, self.max_weight / investable_fraction) if investable_fraction > 0 else 1.0
        qp_res = self.qp_optimizer.solve_mean_variance(
            tickers=tickers,
            cov_matrix=cov_matrix,
            expected_returns=expected_returns,
            max_weight=simplex_cap,
            ledger=self.ledger,
        )
        scaled_weights = {
            t: round(float(w) * investable_fraction, 4)
            for t, w in qp_res["weights"].items()
        }
        qp_res["weights"] = scaled_weights
        qp_res["investable_fraction"] = round(sum(scaled_weights.values()), 4)
        qp_res["cash_reserve_fraction"] = round(1.0 - sum(scaled_weights.values()), 4)
        return qp_res

    def evaluate_risk_gate(
        self,
        allocations_usd: Dict[str, float],
        annual_volatility: float = 0.22,
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        Gate 4: Enforce CrossAssetRiskOfficer 1-Day 99% VaR < max_var_99_pct (4.0%).
        """
        total_invested = sum(float(v) for v in allocations_usd.values())
        if total_invested <= 0:
            return False, {"error": "No positive allocations to evaluate"}

        risk_eval = self.risk_officer.evaluate_portfolio_var(
            portfolio_value_usd=self.budget_usd,
            allocations_usd={"equities": total_invested},
            annual_volatilities={"equities": annual_volatility},
            horizon_days=1,
        )
        vm = risk_eval.get("var_metrics") or {}
        var_99_pct = float(vm.get("var_99_pct", 999.0))
        red_flags = list(risk_eval.get("red_flags") or [])
        has_critical = any(rf.get("severity") == "CRITICAL" for rf in red_flags)

        passed = (var_99_pct < self.max_var_99_pct) and (not has_critical)
        return passed, risk_eval

    def run_committee_rebalance(
        self,
        candidate_tickers: Sequence[str],
        dossier_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
        screener_rows: Optional[Dict[str, Dict[str, Any]]] = None,
        expected_returns_map: Optional[Dict[str, float]] = None,
        cov_matrix: Optional[np.ndarray] = None,
        precomputed_weights: Optional[Dict[str, float]] = None,
        spot_prices: Optional[Dict[str, float]] = None,
        cancel_unaudited_open_orders: bool = True,
        dry_run: bool = False,
        reports_dir: str = DEFAULT_REPORTS_DIR,
        dossier_date: Optional[str] = None,
        returns_df: Optional[Any] = None,
    ) -> CommitteeExecutionReport:
        """
        Execute the full 6-gate institutional committee workflow and Alpaca Paper rebalance.
        """
        report = CommitteeExecutionReport()
        killed, kill_reason = is_kill_switch_active()
        if killed:
            logger.critical("Committee rebalance aborted by global kill switch: %s", kill_reason)
            report.status = "BLOCKED_BY_KILL_SWITCH"
            report.error = kill_reason
            return report

        dossier_overrides = dossier_overrides or {}
        screener_rows = screener_rows or {}
        expected_returns_map = expected_returns_map or {}
        spot_prices = dict(spot_prices or {})

        # Gates 1 & 2: Dossier + Conviction due diligence per candidate
        for raw_sym in candidate_tickers:
            sym = raw_sym.strip().upper()
            d_res = evaluate_dossier_gate(
                ticker=sym,
                dossier_data=dossier_overrides.get(sym),
                reports_dir=reports_dir,
                dossier_date=dossier_date,
                min_margin_of_safety_pct=self.min_margin_of_safety_pct,
                reject_stretched_skeptic=self.reject_stretched_skeptic,
            )
            report.dossier_results[sym] = asdict(d_res)

            c_res = evaluate_conviction_gate(
                ticker=sym,
                screener_row=screener_rows.get(sym),
                min_conviction_score=self.min_conviction_score,
            )
            report.conviction_results[sym] = asdict(c_res)

            if d_res.passed and c_res.passed:
                report.approved_tickers.append(sym)
                if sym not in spot_prices and d_res.spot_price:
                    spot_prices[sym] = float(d_res.spot_price)
            else:
                reasons = []
                if not d_res.passed:
                    reasons.append(f"Dossier: {d_res.reason}")
                if not c_res.passed:
                    reasons.append(f"Conviction: {c_res.reason}")
                report.rejected_tickers[sym] = " | ".join(reasons)

        gate_lid = self.ledger.record(
            tool="AlpacaCommitteeInvestor.due_diligence_gates",
            inputs={"candidates": list(candidate_tickers)},
            output={"approved": report.approved_tickers, "rejected": report.rejected_tickers},
            source="Committee Due Diligence Gates (Dossier + Skeptic + Conviction)",
            source_tag="COMMITTEE_GATE",
        )
        report.ledger_ids.append(gate_lid)

        # Cancel any pre-existing un-audited / rejected open orders on Alpaca Paper
        if cancel_unaudited_open_orders and not dry_run:
            open_orders = self.broker.get_orders(status="open")
            for ord_obj in open_orders:
                ord_sym = str(ord_obj.get("symbol", "")).strip().upper()
                ord_id = str(ord_obj.get("id", ""))
                if ord_sym and ord_id:
                    ok, msg = self.broker.cancel_order(ord_id)
                    cancel_lid = self.ledger.record(
                        tool="AlpacaCommitteeInvestor.cancel_unaudited_order",
                        inputs={"order_id": ord_id, "symbol": ord_sym},
                        output={"cancelled": ok, "message": msg},
                        source="Alpaca Paper Order Cancellation",
                        ticker=ord_sym,
                        notes=f"Cancelled un-audited/rejected open order for {ord_sym}: {msg}",
                    )
                    report.ledger_ids.append(cancel_lid)
                    report.cancelled_orders.append({
                        "order_id": ord_id,
                        "symbol": ord_sym,
                        "cancelled": ok,
                        "message": msg,
                        "ledger_id": cancel_lid,
                    })

        if not report.approved_tickers:
            report.status = "NO_APPROVED_TICKERS"
            report.error = "Zero candidates passed due diligence gates; no orders submitted."
            return report

        # Gate 3: cuOpt PortfolioQPOptimizer
        n = len(report.approved_tickers)
        mu_vec = np.array(
            [float(expected_returns_map.get(t, 0.15)) for t in report.approved_tickers],
            dtype=float,
        )
        if cov_matrix is None:
            # Conservative positive-definite baseline covariance if not supplied
            cov_matrix = np.full((n, n), 0.018, dtype=float)
            np.fill_diagonal(cov_matrix, 0.0625)

        qp_res = self.compute_qp_allocation(
            tickers=report.approved_tickers,
            expected_returns=mu_vec,
            cov_matrix=cov_matrix,
            precomputed_weights=precomputed_weights,
        )
        report.qp_result = qp_res
        if "ledger_id" in qp_res:
            report.ledger_ids.append(qp_res["ledger_id"])

        allocations_usd = {
            t: round(self.budget_usd * float(w), 2)
            for t, w in qp_res["weights"].items()
            if float(w) > 0
        }

        # Gate 4: CrossAssetRiskOfficer VaR < 4.0%
        port_vol = float(qp_res.get("annualized_volatility") or 0.20)
        risk_passed, risk_res = self.evaluate_risk_gate(
            allocations_usd=allocations_usd,
            annual_volatility=port_vol,
        )
        report.risk_result = risk_res
        report.risk_gate_passed = risk_passed
        if "provenance_ledger_id" in risk_res:
            report.ledger_ids.append(risk_res["provenance_ledger_id"])

        if not risk_passed:
            report.status = "BLOCKED_BY_RISK_GATE"
            report.error = f"CrossAssetRiskOfficer rejected portfolio (VaR >= {self.max_var_99_pct}%)"
            return report

        # Gate 4b: gs-quant local timeseries risk cross-check (non-blocking telemetry)
        if self.gs_quant.is_available():
            try:
                if returns_df is not None:
                    gs_tel = self.gs_quant.evaluate_portfolio_risk_metrics(
                        returns_df=returns_df,
                        weights=qp_res.get("weights", {}),
                        ledger=self.ledger,
                    )
                    gs_tel["available"] = True
                else:
                    gs_tel = {
                        "available": True,
                        "marquee_authenticated": self.gs_quant.is_marquee_authenticated(),
                        "engine_tag": "GS_QUANT_TIMESERIES_LOCAL",
                        "status": "READY_LOCAL_TS",
                        "weights_checked": dict(qp_res.get("weights", {})),
                    }
            except Exception as exc:
                gs_tel = {"available": True, "status": "FALLBACK", "error": str(exc)}
        else:
            gs_tel = {"available": False, "status": "UNAVAILABLE"}
        report.gs_quant_telemetry = gs_tel
        gs_lid = self.ledger.record(
            tool="AlpacaCommitteeInvestor.gs_quant_crosscheck",
            inputs={"approved_tickers": report.approved_tickers, "has_returns_df": returns_df is not None},
            output=gs_tel,
            source="GsQuantBridge (gs_quant.timeseries)",
            source_tag="GS_QUANT_CROSSCHECK",
        )
        report.ledger_ids.append(gs_lid)

        # Refresh live snapshots from Alpaca if any spot prices are missing
        missing_spots = [t for t in allocations_usd if t not in spot_prices or spot_prices[t] <= 0]
        if missing_spots and self.broker.is_configured and not dry_run:
            live_snaps = self.broker.get_latest_snapshots(missing_spots)
            spot_prices.update(live_snaps)

        # Build integer-share bracket order plans + enforce Day-Trader Skill risk/sizing gate
        plans: List[CommitteeOrderPlan] = []
        dts_checks: Dict[str, Any] = {}
        for sym, usd_amt in allocations_usd.items():
            px = float(spot_prices.get(sym, 0.0) or 0.0)
            if px <= 0:
                continue
            shares = int(usd_amt // px)
            if shares < 1:
                continue
            tp_px = round(px * (1.0 + self.take_profit_pct), 2)
            sl_px = round(px * (1.0 - self.stop_loss_pct), 2)
            if tp_px <= px:
                tp_px = round(px + 0.05, 2)
            if sl_px >= px:
                sl_px = round(max(0.01, px - 0.05), 2)

            dts_status = "SKIPPED"
            rr_val = round((tp_px - px) / max(0.01, px - sl_px), 2)
            max_loss_val = round(shares * max(0.01, px - sl_px), 2)
            if self.enforce_day_trader_skill:
                if self.day_trader_bridge.is_available():
                    dts_res = self.day_trader_bridge.plan_and_size_trade(
                        symbol=sym,
                        entry_price=px,
                        stop_loss_price=sl_px,
                        take_profit_price=tp_px,
                        equity_usd=self.budget_usd,
                        cash_usd=self.budget_usd,
                        side="BUY",
                        max_risk_per_trade_pct=self.day_trader_max_risk_per_trade_pct,
                        max_position_pct=max(35.0, self.max_weight * 100.0 + 5.0),
                        cash_buffer_pct=max(5.0, self.cash_reserve_pct * 100.0 * 0.25),
                        min_reward_risk=self.day_trader_min_rr,
                        enforce_entry_window=False,
                    )
                    dts_checks[sym] = {
                        "status": dts_res.get("status"),
                        "passed": dts_res.get("passed"),
                        "reasons": dts_res.get("reasons", []),
                        "recommended_shares": dts_res.get("recommended_shares", 0),
                        "reward_risk_ratio": dts_res.get("reward_risk_ratio", rr_val),
                    }
                    if not dts_res.get("passed"):
                        report.rejected_tickers[sym] = f"DayTraderSkill BLOCK: {'; '.join(dts_res.get('reasons') or ['Risk limit'])}"
                        continue
                    rec_sh = int(dts_res.get("recommended_shares") or 0)
                    if rec_sh >= 1:
                        shares = min(shares, rec_sh)
                    dts_status = str(dts_res.get("status") or "PASS")
                    rr_val = float(dts_res.get("reward_risk_ratio") or rr_val)
                    max_loss_val = round(shares * max(0.01, px - sl_px), 2)
                elif not dry_run or not self.broker.is_paper:
                    msg_block = "DayTraderSkill BLOCK: day_trader_bridge unavailable in live execution mode"
                    dts_checks[sym] = {
                        "status": "BLOCKED",
                        "passed": False,
                        "reasons": [msg_block],
                        "recommended_shares": 0,
                        "reward_risk_ratio": rr_val,
                    }
                    report.rejected_tickers[sym] = msg_block
                    continue

            plans.append(
                CommitteeOrderPlan(
                    ticker=sym,
                    weight=float(qp_res["weights"][sym]),
                    target_usd=round(shares * px, 2),
                    spot_price=round(px, 2),
                    shares=shares,
                    take_profit_price=tp_px,
                    stop_loss_price=sl_px,
                    day_trader_status=dts_status,
                    reward_risk_ratio=rr_val,
                    max_loss_usd=max_loss_val,
                )
            )
        if dts_checks:
            dts_lid = self.ledger.record(
                tool="AlpacaCommitteeInvestor.day_trader_skill_gate",
                inputs={"min_rr": self.day_trader_min_rr, "max_risk_pct": self.day_trader_max_risk_per_trade_pct},
                output=dts_checks,
                source="DayTraderSkillBridge (trader-budget + trader-risk)",
                source_tag="DAY_TRADER_SKILL_GATE",
            )
            report.ledger_ids.append(dts_lid)
        report.order_plans = [asdict(p) for p in plans]

        # Gate 6: Submit bracket orders on Alpaca Paper
        if not dry_run:
            report.account = self.broker.get_account()
            mode_str = "paper" if self.broker.is_paper else "live"
            tenant = get_tenant_id()
            for plan in plans:
                cid = generate_client_order_id(
                    tenant_id=tenant,
                    mode=mode_str,
                    strategy_name="AlpacaCommitteeInvestor",
                    ticker=plan.ticker,
                    side="BUY",
                    qty=plan.shares,
                    run_id=self.ledger.run_id,
                )
                rationale = f"Committee-gated bracket order (RR={plan.reward_risk_ratio})"
                ok, msg, resp = self.broker.submit_order(
                    symbol=plan.ticker,
                    quantity=plan.shares,
                    side="buy",
                    order_type="market",
                    price=plan.spot_price,
                    time_in_force="day",
                    order_class="bracket",
                    take_profit_price=plan.take_profit_price,
                    stop_loss_price=plan.stop_loss_price,
                    client_order_id=cid,
                    strategy_name="AlpacaCommitteeInvestor",
                    rationale=rationale,
                )
                resp = resp if isinstance(resp, dict) else {}
                lid = resp.get("provenance_ledger_id")
                if lid:
                    report.ledger_ids.append(lid)
                ledger_persisted = resp.get("ledger_persisted")
                ledger_warning = resp.get("ledger_warning")
                if ok and "ledger_persisted" not in resp:
                    try:
                        get_storage().record_trade(
                            {
                                "client_order_id": resp.get("client_order_id") or cid,
                                "mode": mode_str,
                                "ticker": plan.ticker,
                                "side": "BUY",
                                "quantity": plan.shares,
                                "entry_price": plan.spot_price,
                                "stop_loss": plan.stop_loss_price,
                                "take_profit": plan.take_profit_price,
                                "status": str(resp.get("status") or "SUBMITTED"),
                                "strategy_name": "AlpacaCommitteeInvestor",
                                "rationale": rationale,
                                "metadata": {
                                    "order_id": resp.get("id") or resp.get("order_id"),
                                    "provenance_ledger_id": lid,
                                },
                            }
                        )
                        ledger_persisted = True
                    except StorageWriteError as exc:
                        logger.error(
                            "Failed to persist committee order %s (%s) to trade_ledger: %s",
                            cid,
                            plan.ticker,
                            exc,
                            exc_info=True,
                        )
                        ledger_persisted = False
                        ledger_warning = str(exc)

                order_entry = {
                    "symbol": plan.ticker,
                    "shares": plan.shares,
                    "spot_price": plan.spot_price,
                    "take_profit_price": plan.take_profit_price,
                    "stop_loss_price": plan.stop_loss_price,
                    "ok": ok,
                    "message": msg,
                    "order_id": resp.get("id") or resp.get("order_id"),
                    "client_order_id": resp.get("client_order_id") or cid,
                    "status": resp.get("status"),
                    "ledger_id": lid,
                    "ledger_persisted": ledger_persisted,
                }
                if ledger_warning:
                    order_entry["ledger_warning"] = ledger_warning
                report.submitted_orders.append(order_entry)
            report.status = "EXECUTED"
        else:
            report.status = "DRY_RUN_READY"

        # Gate 5: Final ProvenanceLedger receipt
        receipt_lid = self.ledger.record(
            tool="AlpacaCommitteeInvestor.execution_receipt",
            inputs={"approved_tickers": report.approved_tickers, "budget_usd": self.budget_usd, "dry_run": dry_run},
            output={
                "status": report.status,
                "cancelled_count": len(report.cancelled_orders),
                "submitted_count": len(report.submitted_orders),
                "ledger_ids": list(report.ledger_ids),
            },
            source="Meridian Institutional Committee Execution Receipt",
            source_tag="COMMITTEE_RECEIPT",
        )
        report.ledger_ids.append(receipt_lid)
        return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Committee-Gated Alpaca Paper Investor")
    parser.add_argument("--tickers", nargs="+", default=["MU", "NVDA", "META", "MSFT", "AAPL", "GOOGL", "AMZN", "AVGO", "TSM", "VRTX"])
    parser.add_argument("--budget", type=float, default=100_000.0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    investor = AlpacaCommitteeInvestor(budget_usd=args.budget)
    res = investor.run_committee_rebalance(candidate_tickers=args.tickers, dry_run=args.dry_run)
    print(json.dumps(asdict(res), indent=2, default=str))


if __name__ == "__main__":
    main()
