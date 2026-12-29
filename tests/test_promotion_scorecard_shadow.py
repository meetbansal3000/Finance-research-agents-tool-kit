"""Offline unit tests for Phase 10A PaperShadowEvaluator, TCAModelV2 calibration, and CLI audit."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from scripts import run_paper_shadow_audit as shadow_cli
from tools.promotion_scorecard import (
    PaperShadowConfig,
    PaperShadowEvaluator,
    render_paper_shadow_markdown,
)


def _sample_daily_sessions(n_days: int = 20) -> list[dict]:
    sessions = []
    for i in range(n_days):
        bench = 0.002 if i % 2 == 0 else -0.001
        beta = 0.60
        alpha = 0.0015
        tca_drag_bps = 4.0
        total_ret = beta * bench + alpha - (tca_drag_bps / 10000.0)
        sessions.append(
            {
                "date": f"2026-11-{i + 1:02d}",
                "benchmark_return": bench,
                "portfolio_beta": beta,
                "market_beta_contrib": beta * bench,
                "sleeve_alpha_contrib": alpha,
                "tca_drag_bps": tca_drag_bps,
                "total_return": total_ret,
            }
        )
    return sessions


def test_paper_shadow_evaluator_pass_in_progress_and_blocked_gates() -> None:
    evaluator = PaperShadowEvaluator(
        config=PaperShadowConfig(
            target_shadow_days=20,
            max_allowed_tca_bps=25.0,
            max_ledger_drift_count=0,
            max_risk_breach_count=0,
            max_hot_path_p99_ms=150.0,
        )
    )

    # 1. All 4 hard gates PASS -> READY
    ready = evaluator.evaluate(
        shadow_days=20,
        empirical_slippage_bps=9.5,
        modeled_tca_bps=8.0,
        ledger_drift_count=0,
        risk_breach_count=0,
        hot_path_p99_ms=42.5,
        daily_sessions=_sample_daily_sessions(20),
    )
    assert ready["status"] == "READY"
    assert ready["all_gates_passed"] is True
    assert len(ready["gates"]) == 4
    assert all(g["Status"] == "PASS" and g["passed"] is True for g in ready["gates"])

    # 2. < 20 shadow days with 0 failures -> IN_PROGRESS
    in_prog = evaluator.evaluate(
        shadow_days=14,
        empirical_slippage_bps=10.0,
        modeled_tca_bps=9.0,
        ledger_drift_count=0,
        risk_breach_count=0,
        hot_path_p99_ms=55.0,
    )
    assert in_prog["status"] == "IN_PROGRESS"
    assert in_prog["all_gates_passed"] is False
    g_map = {g["gate_id"]: g for g in in_prog["gates"]}
    assert g_map["shadow_days"]["Status"] == "PENDING"
    assert g_map["tca_calibration"]["Status"] == "PASS"
    assert g_map["ledger_and_risk_integrity"]["Status"] == "PASS"
    assert g_map["hot_path_latency"]["Status"] == "PASS"

    # 3. Missing latency telemetry with 20 days -> IN_PROGRESS
    no_lat = evaluator.evaluate(
        shadow_days=20,
        empirical_slippage_bps=5.0,
        ledger_drift_count=0,
        risk_breach_count=0,
        hot_path_p99_ms=None,
    )
    assert no_lat["status"] == "IN_PROGRESS"
    assert {g["gate_id"]: g["Status"] for g in no_lat["gates"]}["hot_path_latency"] == "PENDING"

    # 4. Gate 2 fail: empirical_slippage_bps > max_allowed_tca_bps -> BLOCKED
    bad_tca = evaluator.evaluate(
        shadow_days=20,
        empirical_slippage_bps=28.5,
        modeled_tca_bps=10.0,
        ledger_drift_count=0,
        risk_breach_count=0,
        hot_path_p99_ms=40.0,
    )
    assert bad_tca["status"] == "BLOCKED"
    assert bad_tca["all_gates_passed"] is False
    assert {g["gate_id"]: g["Status"] for g in bad_tca["gates"]}["tca_calibration"] == "FAIL"

    # 5. Gate 3 fail: ledger_drift_count > 0 or risk_breach_count > 0 -> BLOCKED
    bad_drift = evaluator.evaluate(
        shadow_days=20,
        empirical_slippage_bps=8.0,
        ledger_drift_count=1,
        risk_breach_count=0,
        hot_path_p99_ms=40.0,
    )
    assert bad_drift["status"] == "BLOCKED"
    assert {g["gate_id"]: g["Status"] for g in bad_drift["gates"]}["ledger_and_risk_integrity"] == "FAIL"

    bad_risk = evaluator.evaluate(
        shadow_days=20,
        empirical_slippage_bps=8.0,
        ledger_drift_count=0,
        risk_breach_count=2,
        hot_path_p99_ms=40.0,
    )
    assert bad_risk["status"] == "BLOCKED"
    assert {g["gate_id"]: g["Status"] for g in bad_risk["gates"]}["ledger_and_risk_integrity"] == "FAIL"

    # 6. Gate 4 fail: hot_path_p99_ms >= 150.0 (strict < 150.0 boundary) -> BLOCKED
    at_boundary = evaluator.evaluate(
        shadow_days=20,
        empirical_slippage_bps=8.0,
        ledger_drift_count=0,
        risk_breach_count=0,
        hot_path_p99_ms=150.0,
    )
    assert at_boundary["status"] == "BLOCKED"
    assert {g["gate_id"]: g["Status"] for g in at_boundary["gates"]}["hot_path_latency"] == "FAIL"

    above_boundary = evaluator.evaluate(
        shadow_days=20,
        empirical_slippage_bps=8.0,
        ledger_drift_count=0,
        risk_breach_count=0,
        latency_samples_ms=[20.0, 35.0, 40.0, 190.0],
    )
    assert above_boundary["status"] == "BLOCKED"
    assert above_boundary["summary"]["hot_path_p99_ms"] > 150.0


def test_tca_model_v2_calibration_delta_math_and_actions() -> None:
    evaluator = PaperShadowEvaluator(config=PaperShadowConfig(max_allowed_tca_bps=25.0))

    # BUY: decision=100.0, realized=100.15 -> +15.0 bps adverse
    # SELL: decision=200.0, realized=199.80 -> +10.0 bps adverse
    fills = [
        {"symbol": "SPY", "side": "BUY", "decision_price": 100.0, "realized_price": 100.15, "modeled_tca_bps": 6.0},
        {"symbol": "QQQ", "side": "SELL", "decision_price": 200.0, "realized_price": 199.80, "modeled_tca_bps": 8.0},
    ]
    cal = evaluator.calibrate_tca(fills=fills)
    assert cal["model_version"] == "TCAModelV2"
    assert cal["sample_fills"] == 2
    assert math.isclose(cal["empirical_slippage_bps"], 12.5, abs_tol=1e-4)
    assert math.isclose(cal["modeled_tca_bps"], 7.0, abs_tol=1e-4)
    assert math.isclose(cal["calibrated_tca_delta_bps"], 5.5, abs_tol=1e-4)
    assert math.isclose(cal["recommended_tca_bps"], 12.5, abs_tol=1e-4)
    assert cal["within_budget"] is True
    assert cal["calibration_action"] == "INCREASE_TCA_BUFFER"
    assert math.isclose(cal["per_symbol"]["SPY"]["calibrated_tca_delta_bps"], 9.0, abs_tol=1e-4)
    assert math.isclose(cal["per_symbol"]["QQQ"]["calibrated_tca_delta_bps"], 2.0, abs_tol=1e-4)

    # Model conservative case (realized < modeled by > 1 bps)
    cons = evaluator.calibrate_tca(empirical_slippage_bps=3.0, modeled_tca_bps=9.0)
    assert math.isclose(cons["calibrated_tca_delta_bps"], -6.0, abs_tol=1e-4)
    assert cal["recommended_tca_bps"] >= 0.0
    assert cons["calibration_action"] == "MODEL_CONSERVATIVE"

    # Keep model case (|delta| <= 1.0 bps)
    keep = evaluator.calibrate_tca(empirical_slippage_bps=7.5, modeled_tca_bps=8.0)
    assert keep["calibration_action"] == "KEEP_MODEL"

    # Automatic TCAModelV2 estimation when modeled_tca_bps is not provided on fills
    auto_fills = [
        {
            "symbol": "NVDA",
            "side": "BUY",
            "quantity": 50,
            "decision_price": 140.0,
            "realized_price": 140.14,
            "average_daily_volume": 500_000.0,
            "daily_volatility_pct": 2.0,
        }
    ]
    auto_cal = evaluator.calibrate_tca(fills=auto_fills)
    assert math.isclose(auto_cal["empirical_slippage_bps"], 10.0, abs_tol=1e-4)
    assert auto_cal["modeled_tca_bps"] > 0.0
    assert math.isclose(
        auto_cal["calibrated_tca_delta_bps"],
        auto_cal["empirical_slippage_bps"] - auto_cal["modeled_tca_bps"],
        abs_tol=1e-3,
    )


def test_daily_attribution_sums_and_consistency_check() -> None:
    evaluator = PaperShadowEvaluator()
    sessions = _sample_daily_sessions(5)
    attrib = evaluator.compute_daily_attribution(daily_sessions=sessions)

    assert attrib["consistency_ok"] is True
    totals = attrib["totals"]
    assert totals["days_attributed"] == 5
    assert totals["all_consistent"] is True
    assert abs(totals["residual_bps"]) <= 1e-3

    # Verify sum identity across rows
    sum_beta = sum(d["market_beta_contrib"] for d in attrib["days"])
    sum_alpha = sum(d["sleeve_alpha_contrib"] for d in attrib["days"])
    sum_tca_dec = sum(d["tca_drag_bps"] for d in attrib["days"]) / 10000.0
    sum_total = sum(d["total_return"] for d in attrib["days"])
    assert math.isclose(totals["market_beta_contrib"], sum_beta, abs_tol=1e-5)
    assert math.isclose(totals["sleeve_alpha_contrib"], sum_alpha, abs_tol=1e-5)
    assert math.isclose(totals["total_return"], sum_total, abs_tol=1e-5)
    assert math.isclose(sum_beta + sum_alpha - sum_tca_dec, sum_total, abs_tol=1e-5)

    # Inconsistent attribution must fail consistency_ok
    broken = [
        {
            "date": "2026-12-01",
            "total_return": 0.0200,
            "market_beta_contrib": 0.0050,
            "sleeve_alpha_contrib": 0.0050,
            "tca_drag_bps": 5.0,  # reconstructed = 0.0095 vs 0.0200 -> 105 bps residual
        }
    ]
    bad_attrib = evaluator.compute_daily_attribution(daily_sessions=broken)
    assert bad_attrib["consistency_ok"] is False
    assert bad_attrib["days"][0]["consistent"] is False
    assert abs(bad_attrib["days"][0]["residual_bps"]) > 50.0


def test_run_paper_shadow_audit_cli_readonly_does_not_mutate_portfolio(tmp_path: Path, capsys) -> None:
    journal_dir = tmp_path / "journal"
    reports_dir = tmp_path / "reports"
    journal_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    pf_path = journal_dir / "paper_portfolio.json"
    portfolio = {
        "initial_cash": 100_000.0,
        "cash_balance": 100_500.0,
        "total_equity": 100_500.0,
        "total_unrealized_pnl": 0.0,
        "total_realized_pnl": 500.0,
        "positions": [],
        "open_orders": [],
        "closed_trades": [
            {
                "symbol": "SPY",
                "side": "BUY",
                "entry_price": 500.0,
                "exit_price": 505.0,
                "net_realized_pnl": 490.0,
                "entry_tca_friction_usd": 5.0,
                "exit_tca_friction_usd": 5.0,
                "closed_at": "2026-12-22T20:00:00Z",
            }
        ],
        "brokerage_events": [],
    }
    pf_path.write_text(json.dumps(portfolio, indent=2), encoding="utf-8")
    before_bytes = pf_path.read_bytes()
    before_sha = hashlib.sha256(before_bytes).hexdigest()

    # Write read-only daemon status + drift summary in temp journal
    (journal_dir / "fast_risk_daemon_status.json").write_text(
        json.dumps({"running": True, "ticks": 25, "hot_path_p99_ms": 31.4}),
        encoding="utf-8",
    )
    (journal_dir / "alpaca_drift_2026-12-22.json").write_text(
        json.dumps(
            {
                "session_date": "2026-12-22",
                "paired_count": 2,
                "mean_slippage_bps": 6.2,
                "unpaired_meridian_count": 0,
                "unpaired_alpaca_count": 0,
            }
        ),
        encoding="utf-8",
    )

    out_md = reports_dir / "paper_shadow_scorecard.md"
    rc = shadow_cli.main(
        [
            "--journal-dir",
            str(journal_dir),
            "--reports-dir",
            str(reports_dir),
            "--output",
            str(out_md),
        ]
    )
    assert rc == 0
    assert out_md.is_file()
    md_text = out_md.read_text(encoding="utf-8")
    assert "20-Day Paper Shadow" in md_text
    assert "Hard Promotion Gates" in md_text
    assert "Live TCA Calibration" in md_text
    assert "Daily Post-Close Return Attribution" in md_text
    assert "IN_PROGRESS" in md_text

    # --json mode prints valid JSON
    rc_json = shadow_cli.main(
        [
            "--journal-dir",
            str(journal_dir),
            "--reports-dir",
            str(reports_dir),
            "--output",
            str(out_md),
            "--json",
        ]
    )
    assert rc_json == 0
    captured = capsys.readouterr()
    # Second call output contains valid JSON object
    json_start = captured.out.find("{")
    parsed = json.loads(captured.out[json_start:])
    assert parsed["status"] == "IN_PROGRESS"
    assert len(parsed["gates"]) == 4

    # Strict non-mutation check on paper_portfolio.json
    assert pf_path.read_bytes() == before_bytes
    assert hashlib.sha256(pf_path.read_bytes()).hexdigest() == before_sha

    # Sanity check markdown renderer directly
    rendered = render_paper_shadow_markdown(parsed)
    assert "TCAModelV2" in rendered
