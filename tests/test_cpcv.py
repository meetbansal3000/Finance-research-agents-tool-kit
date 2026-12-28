"""
tests/test_cpcv.py
Unit tests for Stage 5 Hybrid Validation Engine (`tools/calc/cpcv.py`).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from tools.calc.cpcv import (
    compute_deflated_sharpe_ratio,
    compute_factor_alpha,
    compute_pbo,
    generate_cpcv_splits,
    stationary_block_bootstrap,
)


def test_generate_cpcv_splits_purge_embargo_zero_overlap() -> None:
    n_obs = 200
    n_groups = 10
    k_test = 2
    purge = 5
    embargo = 7

    splits = generate_cpcv_splits(
        n_obs=n_obs,
        n_groups=n_groups,
        k_test_groups=k_test,
        purge_bars=purge,
        embargo_bars=embargo,
    )
    assert len(splits) == math.comb(n_groups, k_test)

    test_coverage = np.zeros(n_obs, dtype=int)
    for train_mask, test_mask in splits:
        assert train_mask.dtype == bool
        assert test_mask.dtype == bool
        assert train_mask.shape == (n_obs,)
        assert test_mask.shape == (n_obs,)
        # Strict zero overlap
        assert not np.any(train_mask & test_mask)

        train_idx = np.flatnonzero(train_mask)
        test_idx = np.flatnonzero(test_mask)
        assert test_idx.size == 40
        assert train_idx.size > 0

        # Every train bar strictly respects purge before and embargo after every test bar
        for j in test_idx:
            before = train_idx[train_idx < j]
            after = train_idx[train_idx > j]
            if before.size:
                assert int(j - before[-1]) > purge
            if after.size:
                assert int(after[0] - j) > embargo

        test_coverage += test_mask.astype(int)

    # Every observation appears in test exactly C(n_groups - 1, k_test - 1) times
    assert np.all(test_coverage == math.comb(n_groups - 1, k_test - 1))


def test_generate_cpcv_splits_validation_errors() -> None:
    with pytest.raises(ValueError):
        generate_cpcv_splits(n_obs=5, n_groups=10)
    with pytest.raises(ValueError):
        generate_cpcv_splits(n_obs=100, n_groups=1)
    with pytest.raises(ValueError):
        generate_cpcv_splits(n_obs=100, n_groups=5, k_test_groups=5)
    with pytest.raises(ValueError):
        generate_cpcv_splits(n_obs=100, purge_bars=-1)


def test_deflated_sharpe_ratio_deflates_with_n_trials_and_tails() -> None:
    r1 = compute_deflated_sharpe_ratio(1.5, n_trials=1, n_obs=1000, skewness=0.0, excess_kurtosis=0.0)
    r10 = compute_deflated_sharpe_ratio(1.5, n_trials=10, n_obs=1000, skewness=0.0, excess_kurtosis=0.0)
    r100 = compute_deflated_sharpe_ratio(1.5, n_trials=100, n_obs=1000, skewness=0.0, excess_kurtosis=0.0)
    r1000 = compute_deflated_sharpe_ratio(1.5, n_trials=1000, n_obs=1000, skewness=0.0, excess_kurtosis=0.0)

    assert r1["expected_max_sharpe"] == pytest.approx(0.0, abs=1e-12)
    assert r1["dsr"] == pytest.approx(r1["psr_zero"], abs=1e-12)
    assert 0.0 < r1000["dsr"] < r100["dsr"] < r10["dsr"] < r1["dsr"] < 1.0
    assert r1["expected_max_sharpe"] < r10["expected_max_sharpe"] < r100["expected_max_sharpe"] < r1000["expected_max_sharpe"]

    # Negative skew and fat tails inflate SR estimation error, reducing DSR for a positive observed Sharpe.
    r_normal = compute_deflated_sharpe_ratio(1.5, n_trials=10, n_obs=500, skewness=0.0, excess_kurtosis=0.0)
    r_fat = compute_deflated_sharpe_ratio(1.5, n_trials=10, n_obs=500, skewness=-1.5, excess_kurtosis=6.0)
    assert r_fat["sr_std_error_annualized"] > r_normal["sr_std_error_annualized"]
    assert r_fat["dsr"] < r_normal["dsr"]


def test_deflated_sharpe_ratio_validation_errors() -> None:
    with pytest.raises(ValueError):
        compute_deflated_sharpe_ratio(1.0, n_trials=0, n_obs=100, skewness=0.0, excess_kurtosis=0.0)
    with pytest.raises(ValueError):
        compute_deflated_sharpe_ratio(1.0, n_trials=5, n_obs=1, skewness=0.0, excess_kurtosis=0.0)


def test_compute_pbo_detects_synthetic_overfit_and_true_skill() -> None:
    rng = np.random.default_rng(7)
    n_splits, n_configs = 40, 12

    # Pure overfit: top IS config is consistently inverted OOS
    is_overfit = rng.normal(0.0, 1.0, size=(n_splits, n_configs))
    oos_overfit = -0.8 * is_overfit + rng.normal(0.0, 0.25, size=(n_splits, n_configs))
    pbo_overfit = compute_pbo(is_overfit, oos_overfit)
    assert pbo_overfit > 0.50

    # Genuine persistent edge: top IS config remains top OOS
    true_skill = np.linspace(-1.0, 2.5, n_configs)
    is_good = true_skill[None, :] + rng.normal(0.0, 0.15, size=(n_splits, n_configs))
    oos_good = true_skill[None, :] + rng.normal(0.0, 0.15, size=(n_splits, n_configs))
    pbo_good = compute_pbo(is_good, oos_good)
    assert pbo_good < 0.10

    # 1D single-split compatibility
    assert compute_pbo(np.array([1.0, 3.0, 2.0]), np.array([3.0, 1.0, 2.0])) == pytest.approx(1.0)
    assert compute_pbo(np.array([1.0, 3.0, 2.0]), np.array([1.0, 3.0, 2.0])) == pytest.approx(0.0)


def test_compute_factor_alpha_recovers_known_alpha_and_betas() -> None:
    rng = np.random.default_rng(123)
    n_obs = 1200
    dates = pd.bdate_range("2018-01-02", periods=n_obs)

    mkt_rf = rng.normal(0.0004, 0.011, size=n_obs)
    smb = rng.normal(0.0001, 0.006, size=n_obs)
    hml = rng.normal(0.0001, 0.007, size=n_obs)
    mom = rng.normal(0.0002, 0.008, size=n_obs)
    rf = np.full(n_obs, 0.0001)

    true_alpha_annual_pct = 8.0
    true_alpha_daily = (true_alpha_annual_pct / 100.0) / 252.0
    true_mkt, true_smb, true_hml, true_mom = 1.25, 0.40, -0.35, 0.20

    eps = rng.normal(0.0, 0.0002, size=n_obs)
    strat_ret = pd.Series(
        rf + true_alpha_daily + true_mkt * mkt_rf + true_smb * smb + true_hml * hml + true_mom * mom + eps,
        index=dates,
    )
    ff_df = pd.DataFrame({
        "date": dates,
        "Mkt-RF": mkt_rf,
        "SMB": smb,
        "HML": hml,
        "Mom": mom,
        "RF": rf,
    })

    res = compute_factor_alpha(strat_ret, ff_df)
    assert res["alpha_pct"] == pytest.approx(true_alpha_annual_pct, abs=0.5)
    assert res["mkt_beta"] == pytest.approx(true_mkt, abs=0.03)
    assert res["smb_beta"] == pytest.approx(true_smb, abs=0.03)
    assert res["hml_beta"] == pytest.approx(true_hml, abs=0.03)
    assert res["mom_beta"] == pytest.approx(true_mom, abs=0.03)
    assert res["alpha_tstat"] > 5.0
    assert res["alpha_pvalue"] < 1e-4
    assert res["r_squared"] > 0.95
    assert int(res["n_obs"]) == n_obs


def test_stationary_block_bootstrap_deterministic_ci_bounds() -> None:
    rng = np.random.default_rng(99)
    rets = rng.normal(0.0005, 0.012, size=500)

    out1 = stationary_block_bootstrap(rets, block_size=15, n_boot=500, seed=42)
    out2 = stationary_block_bootstrap(rets, block_size=15, n_boot=500, seed=42)
    assert out1 == out2

    assert out1["max_drawdown_pct_ci_low"] <= out1["max_drawdown_pct_median"] <= out1["max_drawdown_pct_ci_high"] <= 0.0
    assert out1["sharpe_ci_low"] <= out1["sharpe_median"] <= out1["sharpe_ci_high"]
    assert out1["max_drawdown_pct_ci_low"] < out1["max_drawdown_pct_ci_high"]
    assert out1["sharpe_ci_low"] < out1["sharpe_ci_high"]
    assert int(out1["n_boot"]) == 500
    assert int(out1["n_obs"]) == 500
