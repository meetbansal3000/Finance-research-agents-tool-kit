"""Offline unit tests for tools/risk_engine.py and DeskBridge risk_telemetry (Phase 9C)."""

from __future__ import annotations

import copy
import hashlib
import json
import math

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from terminal.desk_bridge import DeskBridge
from tools.risk_engine import (
    PortfolioRiskConfig,
    PortfolioRiskEngine,
    build_risk_telemetry,
)


def test_portfolio_risk_config_defaults_and_validation() -> None:
    cfg = PortfolioRiskConfig()
    assert cfg.target_ann_vol == 0.11
    assert cfg.max_leverage == 1.0
    assert cfg.max_single_weight == 0.25
    assert cfg.max_sector_weight == 0.40
    assert cfg.min_beta == -0.10
    assert cfg.max_beta == 0.85
    assert cfg.daily_loss_limit == -0.03
    assert cfg.max_trailing_dd == -0.12
    assert cfg.macro_throttle_floor == 0.25
    assert cfg.macro_throttle_ceiling == 1.0

    with pytest.raises(ValidationError):
        PortfolioRiskConfig(target_ann_vol=0.0)
    with pytest.raises(ValidationError):
        PortfolioRiskConfig(max_single_weight=1.5)
    with pytest.raises(ValidationError):
        PortfolioRiskConfig(daily_loss_limit=0.05)


def test_apply_volatility_target_diagonal_corr_leverage_and_nan_safety() -> None:
    engine = PortfolioRiskEngine(PortfolioRiskConfig(target_ann_vol=0.11, max_leverage=1.0))

    # Diagonal (uncorrelated): equal 0.5/0.5 with 20% vol -> port_vol = sqrt(0.5^2*0.2^2 * 2) = 0.141421
    raw_weights = {"SPY": 0.50, "QQQ": 0.50}
    vols = {"SPY": 0.20, "QQQ": 0.20}
    snapshot = copy.deepcopy(raw_weights)
    scaled = engine.apply_volatility_target(raw_weights, vols)

    # Non-mutation check
    assert raw_weights == snapshot
    expected_scale = 0.11 / math.sqrt(0.5**2 * 0.2**2 * 2.0)
    assert math.isclose(scaled["SPY"], 0.50 * expected_scale, rel_tol=1e-5)
    assert math.isclose(scaled["QQQ"], 0.50 * expected_scale, rel_tol=1e-5)
    assert sum(abs(v) for v in scaled.values()) <= 1.0 + 1e-9

    # With positive correlation (0.80), portfolio volatility is higher -> scaled weights must be smaller
    corr_np = np.array([[1.0, 0.80], [0.80, 1.0]])
    scaled_corr = engine.apply_volatility_target(raw_weights, vols, corr_matrix=corr_np)
    assert scaled_corr["SPY"] < scaled["SPY"]
    expected_corr_vol = math.sqrt(0.5**2 * 0.2**2 + 0.5**2 * 0.2**2 + 2.0 * 0.5 * 0.5 * 0.2 * 0.2 * 0.80)
    assert math.isclose(scaled_corr["SPY"], 0.50 * (0.11 / expected_corr_vol), rel_tol=1e-5)

    # Also accepts pandas DataFrame corr_matrix & nested dict corr_matrix
    corr_df = pd.DataFrame(corr_np, index=["SPY", "QQQ"], columns=["SPY", "QQQ"])
    scaled_df = engine.apply_volatility_target(raw_weights, vols, corr_matrix=corr_df)
    assert scaled_df == scaled_corr

    # Max leverage cap: very low-vol assets would scale > 1.0 without max_leverage
    low_vol_scaled = engine.apply_volatility_target(
        {"IEF": 0.50, "SHY": 0.50},
        {"IEF": 0.02, "SHY": 0.02},
        target_ann_vol=0.20,
        max_leverage=1.0,
    )
    assert math.isclose(sum(abs(v) for v in low_vol_scaled.values()), 1.0, rel_tol=1e-6)

    # Zero / NaN vols & array inputs handled gracefully without NaNs
    safe_nan = engine.apply_volatility_target(
        {"A": 0.4, "B": 0.4},
        {"A": 0.0, "B": float("nan")},
    )
    assert all(math.isfinite(v) for v in safe_nan.values())
    assert sum(abs(v) for v in safe_nan.values()) <= 1.0 + 1e-9

    arr_scaled = engine.apply_volatility_target(
        np.array([0.5, 0.5]),
        np.array([0.20, 0.20]),
    )
    assert set(arr_scaled.keys()) == {"0", "1"}
    assert math.isclose(arr_scaled["0"], scaled["SPY"], rel_tol=1e-5)


def test_apply_exposure_caps_single_and_sector_preserves_signs_and_no_mutation() -> None:
    engine = PortfolioRiskEngine(PortfolioRiskConfig(max_single_weight=0.25, max_sector_weight=0.40))

    raw = {
        "NVDA": 0.35,   # capped to 0.25
        "MSFT": 0.30,   # capped to 0.25 -> Tech gross 0.50 > 0.40 -> scaled by 0.8 to 0.20 each
        "XOM": -0.32,   # capped to -0.25 (Energy gross 0.25 <= 0.40, untouched)
    }
    sector_map = {"NVDA": "Technology", "MSFT": "Technology", "XOM": "Energy"}
    snapshot = copy.deepcopy(raw)

    capped = engine.apply_exposure_caps(raw, sector_map=sector_map)
    assert raw == snapshot  # Non-mutation

    assert math.isclose(capped["NVDA"], 0.20, abs_tol=1e-6)
    assert math.isclose(capped["MSFT"], 0.20, abs_tol=1e-6)
    assert math.isclose(capped["XOM"], -0.25, abs_tol=1e-6)
    assert abs(capped["NVDA"]) + abs(capped["MSFT"]) <= 0.40 + 1e-6
    assert capped["XOM"] < 0.0  # Direction preserved


def test_apply_beta_collar_clamping_min_max_and_in_range() -> None:
    engine = PortfolioRiskEngine(PortfolioRiskConfig(min_beta=-0.10, max_beta=0.85))

    # 1. Above max_beta: 0.6*1.8 + 0.4*1.2 = 1.56 -> scaled to port_beta = 0.85
    w_high = {"NVDA": 0.60, "AAPL": 0.40}
    betas = {"NVDA": 1.80, "AAPL": 1.20}
    snap = copy.deepcopy(w_high)
    res_high = engine.apply_beta_collar(w_high, betas)
    assert w_high == snap
    port_beta_high = sum(res_high[k] * betas[k] for k in res_high)
    assert math.isclose(port_beta_high, 0.85, abs_tol=1e-5)

    # 2. Already inside [-0.10, 0.85]: unchanged
    w_ok = {"AAPL": 0.40, "TLT": 0.30}
    betas_ok = {"AAPL": 1.10, "TLT": -0.10}
    res_ok = engine.apply_beta_collar(w_ok, betas_ok)
    assert math.isclose(res_ok["AAPL"], 0.40, abs_tol=1e-6)
    assert math.isclose(res_ok["TLT"], 0.30, abs_tol=1e-6)

    # 3. Below min_beta (-0.10): net short beta -0.50 -> scaled to -0.10
    w_neg = {"SPY": -0.50}
    res_neg = engine.apply_beta_collar(w_neg, {"SPY": 1.0})
    assert math.isclose(res_neg["SPY"] * 1.0, -0.10, abs_tol=1e-5)

    # 4. Positive min_beta floor: port_beta 0.10 < 0.25 -> scaled up to 0.25
    res_floor = engine.apply_beta_collar({"SPY": 0.10}, {"SPY": 1.0}, min_beta=0.25, max_beta=0.85)
    assert math.isclose(res_floor["SPY"], 0.25, abs_tol=1e-5)

    # 5. Missing/NaN beta defaults to 1.0
    res_missing = engine.apply_beta_collar({"UNKNOWN": 1.20}, {"UNKNOWN": float("nan")})
    assert math.isclose(res_missing["UNKNOWN"], 0.85, abs_tol=1e-5)


def test_compute_macro_throttle_bounds_monotonicity_and_none_handling() -> None:
    engine = PortfolioRiskEngine()

    # None / NaN handling
    assert engine.compute_macro_throttle(None, None) == 1.0
    assert engine.compute_macro_throttle(float("nan"), float("nan")) == 1.0

    # Strict bounds [0.25, 1.0] across extreme regimes
    for vix in (None, 5.0, 12.0, 20.0, 26.0, 40.0, 80.0, 150.0):
        for curve in (None, -3.0, -1.0, -0.3, 0.0, 0.5, 2.5):
            val = engine.compute_macro_throttle(vix, curve)
            assert 0.25 <= val <= 1.0, f"Out of bounds for vix={vix}, curve={curve}: {val}"

    # Monotonicity: higher VIX lowers throttle; deeper inversion lowers throttle
    calm = engine.compute_macro_throttle(12.0, 1.0)
    elevated = engine.compute_macro_throttle(30.0, 1.0)
    crisis = engine.compute_macro_throttle(60.0, -1.5)
    assert calm > elevated > crisis
    assert math.isclose(crisis, 0.25, abs_tol=1e-6)

    # Partial None still responds smoothly to the available series
    vix_only_high = engine.compute_macro_throttle(45.0, None)
    vix_only_low = engine.compute_macro_throttle(12.0, None)
    assert 0.25 <= vix_only_high < vix_only_low <= 1.0

    curve_only_inv = engine.compute_macro_throttle(None, -1.2)
    curve_only_steep = engine.compute_macro_throttle(None, 1.5)
    assert 0.25 <= curve_only_inv < curve_only_steep <= 1.0


def test_evaluate_drawdown_circuit_breaker_daily_and_trailing_triggers() -> None:
    engine = PortfolioRiskEngine(PortfolioRiskConfig(daily_loss_limit=-0.03, max_trailing_dd=-0.12))

    # Empty & single-point curves
    empty_res = engine.evaluate_drawdown_circuit_breaker([])
    assert empty_res["triggered"] is False
    assert empty_res["target_exposure_scale"] == 1.0

    one_pt = engine.evaluate_drawdown_circuit_breaker([100_000.0])
    assert one_pt["triggered"] is False
    assert one_pt["target_exposure_scale"] == 1.0

    # Healthy curve
    ok = engine.evaluate_drawdown_circuit_breaker([100_000.0, 101_000.0, 99_500.0])
    assert ok["triggered"] is False
    assert ok["reason"] == "OK"
    assert ok["target_exposure_scale"] == 1.0
    assert ok["daily_return"] < 0.0
    assert ok["trailing_drawdown"] < 0.0

    # Daily loss trigger (-4% in 1 day, trailing DD only -4%)
    daily_hit = engine.evaluate_drawdown_circuit_breaker([100_000.0, 100_000.0, 96_000.0])
    assert daily_hit["triggered"] is True
    assert daily_hit["target_exposure_scale"] == 0.0
    assert "DAILY_LOSS_LIMIT" in daily_hit["reason"]
    assert "MAX_TRAILING_DRAWDOWN" not in daily_hit["reason"]

    # Trailing drawdown trigger (-13% from peak, but last day only -1.5%)
    dd_hit = engine.evaluate_drawdown_circuit_breaker([100_000.0, 95_000.0, 88_325.0, 87_000.0])
    assert dd_hit["triggered"] is True
    assert dd_hit["target_exposure_scale"] == 0.0
    assert "MAX_TRAILING_DRAWDOWN" in dd_hit["reason"]
    assert "DAILY_LOSS_LIMIT" not in dd_hit["reason"]

    # Both daily & trailing triggered together
    both_hit = engine.evaluate_drawdown_circuit_breaker([100_000.0, 91_000.0, 87_000.0])
    assert both_hit["triggered"] is True
    assert "DAILY_LOSS_LIMIT" in both_hit["reason"]
    assert "MAX_TRAILING_DRAWDOWN" in both_hit["reason"]


def test_build_risk_telemetry_and_desk_bridge_zero_lookahead_readonly(tmp_path) -> None:
    desk_state = {
        "equity": 100_000.0,
        "cash": 20_000.0,
        "initial_cash": 100_000.0,
        "equity_curve": [100_000.0, 102_000.0, 100_000.0],
        "positions": [
            {"symbol": "NVDA", "side": "BUY", "qty": 300, "current_price": 100.0},   # 30% -> single breach
            {"symbol": "MSFT", "side": "BUY", "qty": 200, "current_price": 100.0},   # 20% -> Tech 50% sector breach
            {"symbol": "XOM", "side": "SELL", "qty": 100, "current_price": 100.0},   # -10% short
        ],
    }
    macro = {"as_of": "2026-12-22", "vix_t1": 22.0, "t10y2y_t1": 0.25}
    snap_state = copy.deepcopy(desk_state)
    snap_macro = copy.deepcopy(macro)

    tel = build_risk_telemetry(desk_state, macro_snapshot=macro)
    assert desk_state == snap_state
    assert macro == snap_macro

    assert tel["lag_mode"] == "t-1"
    assert tel["macro_available"] is True
    assert tel["vix_t1"] == 22.0
    assert tel["t10y2y_t1"] == 0.25
    assert 0.25 <= tel["macro_throttle"] <= 1.0
    assert math.isclose(tel["gross_exposure"], 0.60, abs_tol=1e-4)
    assert math.isclose(tel["net_exposure"], 0.40, abs_tol=1e-4)
    assert math.isclose(tel["cash_pct"], 0.20, abs_tol=1e-4)
    assert tel["drawdown_circuit_breaker"]["triggered"] is False
    breach_types = {(b["type"], b["target"]) for b in tel["concentration"]["breaches"]}
    assert ("SINGLE_NAME_CAP", "NVDA") in breach_types
    assert any(bt == "SECTOR_CAP" for bt, _ in breach_types)

    # Zero-lookahead & read-only DeskBridge verification with temp portfolio + temp macro parquet
    pf_path = tmp_path / "paper_portfolio.json"
    pf_payload = {
        "initial_cash": 100_000.0,
        "cash_balance": 80_000.0,
        "total_equity": 100_000.0,
        "total_unrealized_pnl": 0.0,
        "total_realized_pnl": 0.0,
        "positions": [
            {"position_id": "p1", "symbol": "SPY", "side": "BUY", "quantity": 40, "entry_price": 500.0, "current_price": 500.0}
        ],
        "open_orders": [],
        "closed_trades": [],
        "brokerage_events": [],
    }
    pf_path.write_text(json.dumps(pf_payload, indent=2), encoding="utf-8")
    before_sha = hashlib.sha256(pf_path.read_bytes()).hexdigest()

    macro_pq = tmp_path / "macro_daily.parquet"
    df_base = pd.DataFrame([
        {"date": pd.Timestamp("2026-12-22"), "DGS3MO": 4.40, "VIXCLS": 16.5, "T10Y2Y": 0.20},
        {"date": pd.Timestamp("2026-12-23"), "DGS3MO": 4.42, "VIXCLS": 18.0, "T10Y2Y": 0.15},
    ])
    df_base.to_parquet(macro_pq, index=False)

    bridge = DeskBridge(portfolio_file=pf_path, macro_parquet_path=macro_pq)
    state_base = bridge.get_desk_state()
    rt_base = state_base["risk_telemetry"]
    assert rt_base["vix_t1"] == 16.5
    assert rt_base["t10y2y_t1"] == 0.20

    # Mutate ONLY the latest (t) row aggressively -> t-1 risk_telemetry must remain bit-for-bit identical!
    df_mut = df_base.copy()
    df_mut.loc[df_mut["date"] == pd.Timestamp("2026-12-23"), "VIXCLS"] = 88.0
    df_mut.loc[df_mut["date"] == pd.Timestamp("2026-12-23"), "T10Y2Y"] = -3.0
    df_mut.to_parquet(macro_pq, index=False)

    state_mut = bridge.get_desk_state()
    assert state_mut["risk_telemetry"]["vix_t1"] == rt_base["vix_t1"]
    assert state_mut["risk_telemetry"]["t10y2y_t1"] == rt_base["t10y2y_t1"]
    assert state_mut["risk_telemetry"]["macro_throttle"] == rt_base["macro_throttle"]

    # Strict non-mutation of portfolio JSON on disk
    after_sha = hashlib.sha256(pf_path.read_bytes()).hexdigest()
    assert after_sha == before_sha
