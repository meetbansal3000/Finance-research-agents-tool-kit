"""
tests/test_staggered_alpha_pbo.py
Unit and regression tests for Stage 10 staggered overlapping tranche execution,
macro_vix_term_regime exclusion from cross-sectional Ridge, symmetric CPCV
evaluation, and strict 2025-2026 holdout lock enforcement.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from tools.calc.local_alpha_model import (
    FEATURE_NAMES,
    XS_TECHNICAL_FEATURE_NAMES,
    EnsembleAlphaModel,
    ModelCandidate,
    build_model,
    build_training_panel,
    compute_lagged_rf_daily,
    evaluate_candidates_cpcv,
    export_model_artifact,
    load_model_artifact,
    simulate_portfolio_from_panels,
)


def _make_synthetic_market(
    n_days: int = 240,
    n_syms: int = 6,
    seed: int = 123,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2020-01-02", periods=n_days)
    symbols = [f"ETF{i}" for i in range(n_syms)]

    etf_rows = []
    for s_idx, sym in enumerate(symbols):
        drift = 0.0003 + 0.00008 * s_idx
        rets = rng.normal(drift, 0.011, size=n_days)
        close = 100.0 * np.cumprod(1.0 + rets)
        open_px = close * (1.0 + rng.normal(0.0, 0.0015, size=n_days))
        high = np.maximum(open_px, close) * (1.0 + np.abs(rng.normal(0.003, 0.0015, size=n_days)))
        low = np.minimum(open_px, close) * (1.0 - np.abs(rng.normal(0.003, 0.0015, size=n_days)))
        vol = rng.uniform(500_000.0, 2_000_000.0, size=n_days)
        for d, o, h, lo, c, v in zip(dates, open_px, high, low, close, vol):
            etf_rows.append({"date": d, "symbol": sym, "open": o, "high": h, "low": lo, "close": c, "volume": v})

    macro_df = pd.DataFrame({
        "date": dates,
        "DGS3MO": np.linspace(1.5, 4.5, n_days),
        "VIXCLS": np.clip(19.0 + rng.normal(0.0, 3.0, size=n_days), 10.0, 60.0),
        "T10Y2Y": np.sin(np.linspace(0.0, 4.0, n_days)),
    })
    ff_df = pd.DataFrame({
        "date": dates,
        "Mkt-RF": rng.normal(0.0004, 0.01, size=n_days),
        "SMB": rng.normal(0.0, 0.005, size=n_days),
        "HML": rng.normal(0.0, 0.005, size=n_days),
        "Mom": rng.normal(0.0, 0.005, size=n_days),
        "RF": np.full(n_days, 0.0001),
    })
    return pd.DataFrame(etf_rows), macro_df, ff_df


def test_staggered_n_tranches_1_preserves_exact_backward_compatibility() -> None:
    rng = np.random.default_rng(7)
    n_days, n_syms = 45, 4
    open_arr = 100.0 * np.cumprod(1.0 + rng.normal(0.0005, 0.01, size=(n_days, n_syms)), axis=0)
    close_arr = open_arr * (1.0 + rng.normal(0.0, 0.005, size=(n_days, n_syms)))
    adv_arr = np.full((n_days, n_syms), 1_000_000.0, dtype=float)
    atr_arr = np.full((n_days, n_syms), 1.5, dtype=float)
    score_mat = rng.normal(0.1, 0.5, size=(n_days, n_syms))

    dates = pd.bdate_range("2024-01-02", periods=n_days)
    rf_arr = compute_lagged_rf_daily(dates, macro_df=pd.DataFrame({"date": dates, "DGS3MO": [4.5] * n_days}))

    sim_default = simulate_portfolio_from_panels(
        np.arange(n_days),
        open_arr,
        close_arr,
        adv_arr,
        atr_arr,
        score_mat,
        rf_daily_arr=rf_arr,
        horizon_days=15,
        top_k=2,
        tca_multiplier=1.5,
        inv_vol_sizing=True,
        initial_capital=200_000.0,
    )
    sim_one = simulate_portfolio_from_panels(
        np.arange(n_days),
        open_arr,
        close_arr,
        adv_arr,
        atr_arr,
        score_mat,
        rf_daily_arr=rf_arr,
        horizon_days=15,
        top_k=2,
        n_tranches=1,
        tca_multiplier=1.5,
        inv_vol_sizing=True,
        initial_capital=200_000.0,
    )
    np.testing.assert_array_equal(sim_default["equity_curve"], sim_one["equity_curve"])
    np.testing.assert_array_equal(sim_default["daily_returns"], sim_one["daily_returns"])
    assert sim_default["total_tca_usd"] == sim_one["total_tca_usd"]
    assert sim_default["turnover_dollars"] == sim_one["turnover_dollars"]
    assert sim_default["trades"] == sim_one["trades"]

    with pytest.raises(ValueError, match="n_tranches must be >= 1"):
        simulate_portfolio_from_panels(
            np.arange(n_days),
            open_arr,
            close_arr,
            adv_arr,
            atr_arr,
            score_mat,
            n_tranches=0,
        )


def test_staggered_6_tranches_rotates_one_sixth_per_step_and_holds_60d() -> None:
    # Two assets: flat price 100.0 so share math is exact.
    # Horizon=12, n_tranches=6 => rebal_step=2.
    # Day 0: Asset 0 wins -> all 6 tranches hold Asset 0 (100% of 1/1 slot).
    # Day 2: Asset 1 wins -> Tranche 1 rotates to Asset 1 => 5/6 Asset 0, 1/6 Asset 1.
    # Day 4..10: Tranches 2..5 rotate to Asset 1 => at Day 10, 1/6 Asset 0, 5/6 Asset 1.
    # Day 12 (full horizon): Tranche 0 rotates to Asset 1 => 0% Asset 0, 100% Asset 1.
    n_days = 15
    open_arr = np.full((n_days, 2), 100.0, dtype=float)
    close_arr = np.full((n_days, 2), 100.0, dtype=float)
    adv_arr = np.full((n_days, 2), 10_000_000.0, dtype=float)
    atr_arr = np.full((n_days, 2), 1.0, dtype=float)

    score_mat = np.full((n_days, 2), -1.0, dtype=float)
    score_mat[0, :] = [1.0, -1.0]
    score_mat[1:, :] = [-1.0, 1.0]

    # Single-tranche with forced 2-day rebalance trades 100% on day 2 (turnover ~ $200k).
    # Staggered 6-tranche trades only 1/6 on day 2, 1/6 on day 4, ..., 1/6 on day 12.
    sim_6t = simulate_portfolio_from_panels(
        np.arange(n_days),
        open_arr,
        close_arr,
        adv_arr,
        atr_arr,
        score_mat,
        horizon_days=12,
        top_k=1,
        n_tranches=6,
        tca_multiplier=0.0,
        inv_vol_sizing=False,
        initial_capital=120_000.0,
    )
    # Initial buy: $120,000 of Asset 0 (1 trade).
    # Days 2, 4, 6, 8, 10, 12: each step sells $20k Asset 0 + buys $20k Asset 1 (2 trades/step = 12 trades).
    # Total trades = 1 + 12 = 13; total turnover = $120k + 6 * ($20k + $20k) = $360k.
    assert sim_6t["trades"] == 13
    assert math.isclose(sim_6t["turnover_dollars"], 360_000.0, rel_tol=0.0, abs_tol=200.0)


def test_staggered_6_tranches_partial_cash_earns_lagged_tbill_yield() -> None:
    dates = pd.bdate_range("2024-01-02", periods=14)
    rf_arr = compute_lagged_rf_daily(dates, macro_df=pd.DataFrame({"date": dates, "DGS3MO": [5.04] * 14}))
    expected_daily_rf = 5.04 / 100.0 / 252.0

    open_arr = np.full((14, 2), 100.0, dtype=float)
    close_arr = np.full((14, 2), 100.0, dtype=float)
    adv_arr = np.full((14, 2), 1_000_000.0, dtype=float)
    atr_arr = np.full((14, 2), 1.5, dtype=float)

    # Day 0: 1 of 2 top_k slots active => 50% equity, 50% cash across all 6 tranches.
    # Day 2: both symbols drop below trend gate (scores < 0) => Tranche 1 exits to cash => 5/6 * 50% equity.
    score_mat = np.full((14, 2), -1.0, dtype=float)
    score_mat[0, 0] = 1.0

    sim_zero = simulate_portfolio_from_panels(
        np.arange(14),
        open_arr,
        close_arr,
        adv_arr,
        atr_arr,
        score_mat,
        rf_daily_arr=None,
        horizon_days=12,
        top_k=2,
        n_tranches=6,
        tca_multiplier=0.0,
        initial_capital=120_000.0,
    )
    sim_rf = simulate_portfolio_from_panels(
        np.arange(14),
        open_arr,
        close_arr,
        adv_arr,
        atr_arr,
        score_mat,
        rf_daily_arr=rf_arr,
        horizon_days=12,
        top_k=2,
        n_tranches=6,
        tca_multiplier=0.0,
        initial_capital=120_000.0,
    )
    assert sim_rf["equity_curve"][-1] > sim_zero["equity_curve"][-1]
    # Day 1 return (50% cash) equals 0.5 * expected_daily_rf; Day 3 return (58.33% cash) > Day 1 return.
    assert math.isclose(sim_rf["daily_returns"][0], 0.5 * expected_daily_rf, rel_tol=0.0, abs_tol=1e-12)
    assert sim_rf["daily_returns"][2] > sim_rf["daily_returns"][0]


def test_exclude_macro_vix_term_regime_from_ridge_and_artifact_roundtrip(tmp_path) -> None:
    assert len(FEATURE_NAMES) == 7
    assert len(XS_TECHNICAL_FEATURE_NAMES) == 6
    assert "macro_vix_term_regime" not in XS_TECHNICAL_FEATURE_NAMES

    rng = np.random.default_rng(99)
    n_dates, n_syms = 30, 6
    n_rows = n_dates * n_syms
    dates = np.repeat(np.arange(n_dates), n_syms)
    x = rng.normal(0.0, 1.0, size=(n_rows, len(FEATURE_NAMES)))
    true_w = np.array([0.02, 0.04, 0.01, 0.015, 0.005, 0.02, -0.35])
    y = x @ true_w + rng.normal(0.0, 0.01, size=n_rows)

    ens_no_macro = build_model(
        "ensemble",
        {
            "momentum_weight": 0.5,
            "ridge_weight": 0.5,
            "ridge_alpha": 500.0,
            "exclude_macro_regime": True,
        },
        feature_names=FEATURE_NAMES,
    )
    assert isinstance(ens_no_macro, EnsembleAlphaModel)
    ens_no_macro.fit(x, y)

    macro_idx = FEATURE_NAMES.index("macro_vix_term_regime")
    assert ens_no_macro.ridge_col_indices_ is not None
    assert macro_idx not in ens_no_macro.ridge_col_indices_
    assert len(ens_no_macro.ridge_col_indices_) == 6

    preds_base = ens_no_macro.predict(x, dates=dates)
    x_mut_macro = x.copy()
    x_mut_macro[:, macro_idx] = 500.0
    np.testing.assert_array_equal(preds_base, ens_no_macro.predict(x_mut_macro, dates=dates))

    art_path = tmp_path / "ensemble_no_macro.json"
    export_model_artifact(
        ens_no_macro,
        art_path,
        feature_names=FEATURE_NAMES,
        horizon_days=60,
        train_window={"start": "2016-01-04", "end": "2024-12-31", "n_rows": n_rows, "n_dates": n_dates},
        validation_summary={"pbo": 0.10},
        holdout_gate={"passed": False},
        holdout_locked=True,
        macro_t10y2y_available=True,
    )
    loaded, _ = load_model_artifact(art_path, verify_hash=True)
    assert isinstance(loaded, EnsembleAlphaModel)
    assert loaded.exclude_macro_regime is True
    assert macro_idx not in (loaded.ridge_col_indices_ or [])
    np.testing.assert_array_equal(preds_base, loaded.predict(x_mut_macro, dates=dates))


def test_evaluate_candidates_cpcv_symmetric_tranches_and_n_tranches_override() -> None:
    etf_df, macro_df, ff_df = _make_synthetic_market(n_days=240, n_syms=6, seed=55)
    panel, _ = build_training_panel(etf_df, macro_df, ff_df, horizon_days=12)

    cands = [
        ModelCandidate(
            "ensemble",
            {
                "momentum_weight": 0.5,
                "ridge_weight": 0.5,
                "ridge_alpha": 250.0,
                "exclude_macro_regime": True,
                "n_tranches": 6,
            },
        ),
        ModelCandidate(
            "ensemble",
            {
                "momentum_weight": 0.5,
                "ridge_weight": 0.5,
                "ridge_alpha": 500.0,
                "exclude_macro_regime": True,
                "n_tranches": 6,
            },
        ),
        ModelCandidate(
            "ensemble",
            {
                "momentum_weight": 0.5,
                "ridge_weight": 0.5,
                "ridge_alpha": 1000.0,
                "exclude_macro_regime": True,
                "n_tranches": 6,
            },
        ),
    ]
    res = evaluate_candidates_cpcv(
        panel,
        candidates=cands,
        feature_names=FEATURE_NAMES,
        horizon_days=12,
        n_groups=5,
        k_test_groups=1,
        purge_bars=12,
        embargo_bars=12,
        etf_df=etf_df,
        macro_df=macro_df,
        ff_factors_df=ff_df,
        tca_multiplier=1.5,
        trend_dist50_min=0.0,
        inv_vol_sizing=True,
    )
    assert res["n_splits"] == 5
    assert 0.0 <= res["pbo"] <= 1.0
    assert all(s["n_tranches"] == 6 for s in res["candidate_summaries"])
    assert all(s["evaluation_mode"] == "aligned_daily_portfolio" for s in res["candidate_summaries"])


def test_stage10_runner_enforces_locked_2024_holdout_boundary() -> None:
    import scripts.run_stage10_staggered_alpha as stage10

    assert stage10.LOCKED_END == pd.Timestamp("2024-12-31")
    with pytest.raises(AssertionError, match="Holdout safety violation"):
        stage10._load_lake(max_date=pd.Timestamp("2025-01-01"))
    etf_locked, macro_locked, ff_locked = stage10._load_lake(max_date=stage10.LOCKED_END)
    assert etf_locked["date"].max() <= stage10.LOCKED_END
    assert macro_locked["date"].max() <= stage10.LOCKED_END
    assert ff_locked["date"].max() <= stage10.LOCKED_END
