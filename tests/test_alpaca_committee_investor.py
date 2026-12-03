"""
tests/test_alpaca_committee_investor.py
Unit tests for tools/alpaca_committee_investor.py:
- Gate 1: Audited Research Dossier & Skeptic parser/gate
- Gate 2: ConvictionPipeline / WatchlistScreener gate
- Gate 3: cuOpt PortfolioQPOptimizer allocation & cash reserve enforcement
- Gate 4: CrossAssetRiskOfficer 1-Day 99% VaR < 4.0% gate
- Gate 5: ProvenanceLedger audit trail
- Gate 6: AlpacaBrokerClient paper-only guard, un-audited order cancellation, and bracket order dispatch
"""

from __future__ import annotations

from unittest.mock import MagicMock

import numpy as np
import pytest

from tools.alpaca_committee_investor import (
    ALPACA_PAPER_URL,
    AlpacaCommitteeInvestor,
    evaluate_conviction_gate,
    evaluate_dossier_gate,
    find_latest_dossier,
    parse_dossier_markdown,
)
from tools.broker_client import AlpacaBrokerClient


SAMPLE_DOSSIER_PASS = """
# Equity Research Dossier: MU
**Audit Status:** **PASS WITH FLAGS**
Current market price trades at $646.95 per share.
Baseline DCF fair value estimate is $1,199.90 per share.
**Adversarial Verdict:** **ROBUST**
"""

SAMPLE_DOSSIER_STRETCHED = """
# Equity Research Dossier: AAPL
**Audit Status:** **PASS WITH FLAGS**
Current Market Price: $358.54
Baseline Fair Value (DCF): **$155.41**
**Thesis Verdict:** **STRETCHED**
"""


def _make_mock_broker(open_orders=None):
    broker = MagicMock(spec=AlpacaBrokerClient)
    broker.is_paper = True
    broker.base_url = ALPACA_PAPER_URL
    broker.is_configured = True
    broker.get_orders.return_value = open_orders or []
    broker.cancel_order.return_value = (True, "Cancelled")
    broker.get_account.return_value = {
        "status": "ACTIVE",
        "equity": "100000.00",
        "cash": "100000.00",
        "buying_power": "120000.00",
    }
    counter = {"n": 0}

    def _submit(**kwargs):
        counter["n"] += 1
        return (
            True,
            "Submitted",
            {
                "id": f"ord-{counter['n']}",
                "status": "accepted",
                "provenance_ledger_id": f"LEDGER_ORD_{counter['n']}",
            },
        )

    broker.submit_order.side_effect = _submit
    return broker


def test_find_and_parse_dossier(tmp_path):
    mu_dir = tmp_path / "MU_2026-11-28"
    mu_dir.mkdir()
    dossier_file = mu_dir / "final_report.md"
    dossier_file.write_text(SAMPLE_DOSSIER_PASS, encoding="utf-8")

    found = find_latest_dossier("mu", reports_dir=str(tmp_path))
    assert found == str(dossier_file)

    parsed = parse_dossier_markdown(SAMPLE_DOSSIER_PASS)
    assert parsed["audit_status"] == "PASS WITH FLAGS"
    assert parsed["spot_price"] == 646.95
    assert parsed["dcf_fair_value"] == 1199.90
    assert parsed["margin_of_safety_pct"] == 85.47
    assert parsed["skeptic_verdict"] == "ROBUST"


def test_evaluate_dossier_gate_pass_and_rejections(tmp_path):
    mu_dir = tmp_path / "MU_2026-11-28"
    mu_dir.mkdir()
    (mu_dir / "final_report.md").write_text(SAMPLE_DOSSIER_PASS, encoding="utf-8")

    res_pass = evaluate_dossier_gate("MU", reports_dir=str(tmp_path), min_margin_of_safety_pct=0.0)
    assert res_pass.passed is True
    assert res_pass.audit_status == "PASS WITH FLAGS"

    res_missing = evaluate_dossier_gate("TSM", reports_dir=str(tmp_path))
    assert res_missing.passed is False
    assert "Missing" in res_missing.reason

    aapl_dir = tmp_path / "AAPL_2026-11-28"
    aapl_dir.mkdir()
    (aapl_dir / "final_report.md").write_text(SAMPLE_DOSSIER_STRETCHED, encoding="utf-8")

    res_neg_mos = evaluate_dossier_gate("AAPL", reports_dir=str(tmp_path), min_margin_of_safety_pct=0.0)
    assert res_neg_mos.passed is False
    assert "Margin of Safety" in res_neg_mos.reason

    res_stretched = evaluate_dossier_gate(
        "AAPL",
        reports_dir=str(tmp_path),
        min_margin_of_safety_pct=-200.0,
        reject_stretched_skeptic=True,
    )
    assert res_stretched.passed is False
    assert "STRETCHED" in res_stretched.reason


def test_evaluate_conviction_gate():
    ok_row = {"status": "OK", "conviction_score": 85, "stance": "High-Conviction Buy", "divergence_spread": 0.0}
    assert evaluate_conviction_gate("MU", ok_row, min_conviction_score=60).passed is True

    low_row = {"status": "OK", "conviction_score": 55, "stance": "Neutral", "divergence_spread": 0.0}
    res_low = evaluate_conviction_gate("MSFT", low_row, min_conviction_score=60)
    assert res_low.passed is False
    assert "55 < minimum 60" in res_low.reason

    neutral_row = {"status": "OK", "conviction_score": 70, "stance": "Neutral", "divergence_spread": 0.0}
    res_neutral = evaluate_conviction_gate("GOOGL", neutral_row, min_conviction_score=60)
    assert res_neutral.passed is False
    assert "not in allowed stances" in res_neutral.reason

    assert evaluate_conviction_gate("TSM", None).passed is False


def test_paper_only_guard():
    live_broker = MagicMock(spec=AlpacaBrokerClient)
    live_broker.is_paper = False
    live_broker.base_url = "https://api.alpaca.markets"
    with pytest.raises(ValueError, match="paper mode"):
        AlpacaCommitteeInvestor(broker_client=live_broker)


def test_qp_allocation_and_risk_gate():
    broker = _make_mock_broker()
    investor = AlpacaCommitteeInvestor(
        budget_usd=100_000.0,
        max_weight=0.30,
        cash_reserve_pct=0.20,
        max_var_99_pct=4.0,
        broker_client=broker,
    )
    cov = np.diag([0.09, 0.04, 0.06, 0.05])
    mu = np.array([0.40, 0.20, 0.25, 0.22], dtype=float)

    qp = investor.compute_qp_allocation(
        tickers=["MU", "VRTX", "META", "AAPL"],
        expected_returns=mu,
        cov_matrix=cov,
    )
    assert qp.get("is_psd", True) is True
    assert qp["investable_fraction"] <= 0.8001
    assert qp["cash_reserve_fraction"] >= 0.1999

    qp_pre = investor.compute_qp_allocation(
        tickers=["MU", "VRTX", "META", "AAPL"],
        expected_returns=mu,
        cov_matrix=cov,
        precomputed_weights={"MU": 0.24, "VRTX": 0.2373, "META": 0.0827, "AAPL": 0.24},
    )
    assert qp_pre["min_eigenvalue_psd"] >= 0.0
    assert qp_pre["investable_fraction"] == pytest.approx(0.80, abs=1e-4)
    assert qp_pre["cash_reserve_fraction"] == pytest.approx(0.20, abs=1e-4)
    assert all(w <= 0.3001 for w in qp_pre["weights"].values())

    passed, risk_eval = investor.evaluate_risk_gate(
        allocations_usd={"MU": 24_000.0, "VRTX": 23_728.0},
        annual_volatility=0.22,
    )
    assert passed is True
    assert risk_eval["var_metrics"]["var_99_pct"] < 4.0


def test_run_committee_rebalance_executes_cancels_and_brackets():
    existing_open = [
        {"id": "msft-open-1", "symbol": "MSFT"},
        {"id": "aapl-open-1", "symbol": "AAPL"},
    ]
    broker = _make_mock_broker(open_orders=existing_open)
    investor = AlpacaCommitteeInvestor(
        budget_usd=100_000.0,
        max_weight=0.30,
        cash_reserve_pct=0.20,
        max_var_99_pct=4.0,
        min_conviction_score=60,
        min_margin_of_safety_pct=-200.0,
        reject_stretched_skeptic=False,
        broker_client=broker,
    )

    dossier_overrides = {
        "MU": {"audit_status": "PASS WITH FLAGS", "spot_price": 646.95, "dcf_fair_value": 1199.90, "skeptic_verdict": "ROBUST"},
        "VRTX": {"audit_status": "PASS WITH FLAGS", "spot_price": 534.57, "dcf_fair_value": 309.81, "skeptic_verdict": "STRETCHED"},
        "MSFT": {"audit_status": "PASS WITH FLAGS", "spot_price": 492.85, "dcf_fair_value": 208.10, "skeptic_verdict": "STRETCHED"},
    }
    screener_rows = {
        "MU": {"status": "OK", "conviction_score": 85, "stance": "High-Conviction Buy"},
        "VRTX": {"status": "OK", "conviction_score": 78, "stance": "Accumulate / Watchlist"},
        "MSFT": {"status": "OK", "conviction_score": 55, "stance": "Neutral"},
    }
    precomputed = {"MU": 0.24, "VRTX": 0.2373}

    report = investor.run_committee_rebalance(
        candidate_tickers=["MU", "VRTX", "MSFT"],
        dossier_overrides=dossier_overrides,
        screener_rows=screener_rows,
        precomputed_weights=precomputed,
        cov_matrix=np.array([[0.09, 0.015], [0.015, 0.05]], dtype=float),
        expected_returns_map={"MU": 0.50, "VRTX": 0.25},
        cancel_unaudited_open_orders=True,
        dry_run=False,
    )

    assert report.status == "EXECUTED"
    assert report.approved_tickers == ["MU", "VRTX"]
    assert "MSFT" in report.rejected_tickers
    assert len(report.cancelled_orders) == 2
    assert broker.cancel_order.call_count == 2
    assert report.risk_gate_passed is True
    assert len(report.submitted_orders) == 2
    assert len(report.ledger_ids) >= 5

    mu_plan = next(p for p in report.order_plans if p["ticker"] == "MU")
    assert mu_plan["shares"] == int(24_000.0 // 646.95)
    assert mu_plan["take_profit_price"] == round(646.95 * 1.20, 2)
    assert mu_plan["stop_loss_price"] == round(646.95 * 0.90, 2)

    for call in broker.submit_order.call_args_list:
        assert call.kwargs["order_class"] == "bracket"
        assert call.kwargs["side"] == "buy"


def test_run_committee_rebalance_blocked_by_risk_gate():
    broker = _make_mock_broker()
    investor = AlpacaCommitteeInvestor(
        budget_usd=100_000.0,
        max_var_99_pct=0.5,  # Impossible threshold to force risk-gate block
        min_margin_of_safety_pct=-200.0,
        reject_stretched_skeptic=False,
        broker_client=broker,
    )
    report = investor.run_committee_rebalance(
        candidate_tickers=["MU"],
        dossier_overrides={"MU": {"audit_status": "PASS", "spot_price": 646.95, "dcf_fair_value": 1199.90, "skeptic_verdict": "ROBUST"}},
        screener_rows={"MU": {"status": "OK", "conviction_score": 85, "stance": "High-Conviction Buy"}},
        cov_matrix=np.array([[0.12]], dtype=float),
        expected_returns_map={"MU": 0.30},
        dry_run=False,
    )
    assert report.status == "BLOCKED_BY_RISK_GATE"
    assert report.risk_gate_passed is False
    assert broker.submit_order.call_count == 0
