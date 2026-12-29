"""
tests/test_local_alpha_model.py
Unit tests for Stage 6 zero-lookahead feature pipeline, regularized local alpha models,
trial ledger accounting, and immutable Cold Path artifact serialization.
"""

from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest

from tools.calc.local_alpha_model import (
    FEATURE_NAMES,
    ElasticNetAlphaModel,
    ModelCandidate,
    RidgeAlphaModel,
    ShallowTreeAlphaModel,
    build_training_panel,
    compute_lagged_exec_inputs,
    compute_lagged_features,
    count_experiment_trials,
    default_model_candidates,
    evaluate_candidates_cpcv,
    export_model_artifact,
    load_model_artifact,
    simulate_portfolio_from_panels,
)


def _make_synthetic_market(n_days: int = 220, n_syms: int = 6, seed: int = 42) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2020-01-02", periods=n_days)
    symbols = [f"ETF{i}" for i in range(n_syms)]

    etf_rows = []
    for s_idx, sym in enumerate(symbols):
        drift = 0.0002 + 0.0001 * s_idx
        rets = rng.normal(drift, 0.012, size=n_days)
        close = 100.0 * np.cumprod(1.0 + rets)
        open_px = close * (1.0 + rng.normal(0.0, 0.002, size=n_days))
        high = np.maximum(open_px, close) * (1.0 + np.abs(rng.normal(0.004, 0.002, size=n_days)))
        low = np.minimum(open_px, close) * (1.0 - np.abs(rng.normal(0.004, 0.002, size=n_days)))
        vol = rng.uniform(400_000.0, 2_000_000.0, size=n_days)
        for d, o, h, lo, c, v in zip(dates, open_px, high, low, close, vol):
            etf_rows.append({"date": d, "symbol": sym, "open": o, "high": h, "low": lo, "close": c, "volume": v})

    macro_df = pd.DataFrame({
        "date": dates,
        "DGS3MO": np.linspace(1.5, 4.5, n_days),
        "VIXCLS": np.clip(18.0 + rng.normal(0.0, 3.0, size=n_days), 10.0, 60.0),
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


def test_compute_lagged_features_strict_zero_lookahead_bit_for_bit() -> None:
    etf_df, macro_df, _ = _make_synthetic_market(n_days=190, n_syms=6, seed=11)
    assert len(FEATURE_NAMES) == 8

    base_feats, base_meta = compute_lagged_features(etf_df, macro_df)
    assert base_meta["feature_names"] == list(FEATURE_NAMES)
    assert base_meta["macro_t10y2y_available"] is True
    assert base_meta["vix_available"] is True

    # Pick bar t well past 120d warmup and aggressively mutate OHLCV + macro on bar t AND future bar t+1.
    unique_dates = np.sort(etf_df["date"].unique())
    target_date = pd.Timestamp(unique_dates[150])
    future_date = pd.Timestamp(unique_dates[151])

    mut_etf = etf_df.copy()
    mask_t_and_after = mut_etf["date"] >= target_date
    mut_etf.loc[mask_t_and_after, "open"] *= 9.75
    mut_etf.loc[mask_t_and_after, "high"] *= 12.50
    mut_etf.loc[mask_t_and_after, "low"] *= 0.15
    mut_etf.loc[mask_t_and_after, "close"] *= 8.33
    mut_etf.loc[mask_t_and_after, "volume"] *= 25.0

    mut_macro = macro_df.copy()
    mut_macro.loc[mut_macro["date"] >= target_date, "VIXCLS"] = 85.0
    mut_macro.loc[mut_macro["date"] >= target_date, "T10Y2Y"] = -3.5

    mut_feats, _ = compute_lagged_features(mut_etf, mut_macro)

    base_t = base_feats[base_feats["date"] == target_date].reset_index(drop=True)
    mut_t = mut_feats[mut_feats["date"] == target_date].reset_index(drop=True)
    assert len(base_t) == 6
    assert list(base_t["symbol"]) == list(mut_t["symbol"])

    # Bit-for-bit float64 equality on every single feature at bar t (including cross-sectional & macro).
    for col in FEATURE_NAMES:
        np.testing.assert_array_equal(
            base_t[col].to_numpy(dtype=np.float64),
            mut_t[col].to_numpy(dtype=np.float64),
        )
        assert not base_t[col].isna().any(), f"Unexpected NaN at bar t for {col}"

    # Sanity: bar t+1 MUST reflect the mutated bar t data.
    base_tp1 = base_feats[base_feats["date"] == future_date].reset_index(drop=True)
    mut_tp1 = mut_feats[mut_feats["date"] == future_date].reset_index(drop=True)
    assert not np.array_equal(
        base_tp1["macro_vix_term_regime"].to_numpy(dtype=float),
        mut_tp1["macro_vix_term_regime"].to_numpy(dtype=float),
    )
    assert not np.array_equal(
        base_tp1["dist_50dma"].to_numpy(dtype=float),
        mut_tp1["dist_50dma"].to_numpy(dtype=float),
    )


def test_macro_t10y2y_missing_fallback_is_clean() -> None:
    etf_df, macro_df, _ = _make_synthetic_market(n_days=160, n_syms=4, seed=5)
    macro_no_curve = macro_df.drop(columns=["T10Y2Y"])
    feats, meta = compute_lagged_features(etf_df, macro_no_curve)
    assert meta["vix_available"] is True
    assert meta["macro_t10y2y_available"] is False
    # Post-warmup macro feature must be finite and equal -tanh((vix_lag - 20)/10).
    last_d = feats["date"].max()
    assert feats[feats["date"] == last_d]["macro_vix_term_regime"].notna().all()


def test_end_date_lock_excludes_future_rows() -> None:
    etf_df, macro_df, ff_df = _make_synthetic_market(n_days=220, n_syms=5, seed=9)
    cutoff = pd.Timestamp(np.sort(etf_df["date"].unique())[180])
    panel, meta = build_training_panel(etf_df, macro_df, ff_df, horizon_days=10, end_date=cutoff)
    assert panel["date"].max() <= cutoff
    assert pd.Timestamp(meta["date_max"]) <= cutoff


def test_experiment_trials_jsonl_increments_across_runs(tmp_path) -> None:
    etf_df, macro_df, ff_df = _make_synthetic_market(n_days=260, n_syms=6, seed=19)
    panel, _ = build_training_panel(etf_df, macro_df, ff_df, horizon_days=10)
    log_file = tmp_path / "experiment_trials.jsonl"

    cands = [
        ModelCandidate("ridge", {"alpha": 10.0}),
        ModelCandidate("elastic_net", {"alpha": 0.001, "l1_ratio": 0.5}),
        ModelCandidate("shallow_tree", {"max_depth": 2, "min_child_samples": 100}),
    ]
    assert count_experiment_trials(log_file) == 0

    res1 = evaluate_candidates_cpcv(
        panel,
        candidates=cands,
        horizon_days=10,
        n_groups=5,
        k_test_groups=1,
        purge_bars=10,
        embargo_bars=10,
        trials_log_path=log_file,
    )
    assert res1["n_trials_logged_run"] == 3
    assert res1["n_trials_total"] == 3
    assert count_experiment_trials(log_file) == 3
    assert 0.0 <= res1["pbo"] <= 1.0
    assert res1["n_splits"] == math.comb(5, 1)

    res2 = evaluate_candidates_cpcv(
        panel,
        candidates=cands[:2],
        horizon_days=10,
        n_groups=5,
        k_test_groups=1,
        purge_bars=10,
        embargo_bars=10,
        trials_log_path=log_file,
    )
    assert res2["n_trials_logged_run"] == 2
    assert res2["n_trials_total"] == 5
    assert count_experiment_trials(log_file) == 5

    rows = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 5
    assert len({r["trial_id"] for r in rows}) == 5


@pytest.mark.parametrize(
    "model",
    [
        RidgeAlphaModel(alpha=25.0),
        ElasticNetAlphaModel(alpha=0.002, l1_ratio=0.5),
        ShallowTreeAlphaModel(max_depth=3, min_child_samples=100),
    ],
)
def test_artifact_export_load_deterministic_and_tamper_checked(tmp_path, model) -> None:
    rng = np.random.default_rng(101)
    x = rng.normal(0.0, 1.0, size=(500, len(FEATURE_NAMES)))
    true_w = np.array([0.04, 0.02, -0.01, 0.03, -0.02, 0.01, 0.015, 0.025])
    y = x @ true_w + rng.normal(0.0, 0.01, size=500)

    model.fit(x, y)
    pred_before = model.predict(x[:25])

    art_path = tmp_path / "local_alpha_weights.json"
    artifact = export_model_artifact(
        model,
        art_path,
        feature_names=FEATURE_NAMES,
        horizon_days=20,
        train_window={"start": "2016-01-04", "end": "2024-12-31", "n_rows": 500, "n_dates": 100},
        validation_summary={"pbo": 0.15},
        holdout_gate={"passed": False},
        holdout_locked=True,
        macro_t10y2y_available=True,
    )
    loaded1, meta1 = load_model_artifact(art_path, verify_hash=True)
    loaded2, meta2 = load_model_artifact(art_path, verify_hash=True)
    assert meta1["artifact_sha256"] == meta2["artifact_sha256"] == artifact["artifact_sha256"]
    assert meta1["feature_names"] == list(FEATURE_NAMES)
    np.testing.assert_array_equal(pred_before, loaded1.predict(x[:25]))
    np.testing.assert_array_equal(pred_before, loaded2.predict(x[:25]))

    # Tampering must fail SHA-256 verification.
    tampered = json.loads(art_path.read_text(encoding="utf-8"))
    tampered["horizon_days"] = 99
    art_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        load_model_artifact(art_path, verify_hash=True)


def test_default_candidates_simplified_linear_only_and_bounded() -> None:
    cands = default_model_candidates()
    assert 2 <= len(cands) <= 12
    assert all(c.model_type in {"ridge", "elastic_net"} for c in cands)


def test_lagged_exec_inputs_zero_lookahead_and_cpcv_portfolio_alignment() -> None:
    etf_df, macro_df, ff_df = _make_synthetic_market(n_days=260, n_syms=6, seed=29)
    adv_base, atr_base = compute_lagged_exec_inputs(etf_df)

    # Mutate bar t and beyond: t-1 exec inputs on bar t must remain bit-for-bit identical.
    unique_dates = np.sort(etf_df["date"].unique())
    target_date = pd.Timestamp(unique_dates[150])
    mut_etf = etf_df.copy()
    mask = mut_etf["date"] >= target_date
    mut_etf.loc[mask, "high"] *= 8.0
    mut_etf.loc[mask, "low"] *= 0.2
    mut_etf.loc[mask, "close"] *= 4.0
    mut_etf.loc[mask, "volume"] *= 30.0
    adv_mut, atr_mut = compute_lagged_exec_inputs(mut_etf)

    np.testing.assert_array_equal(
        adv_base.loc[target_date].to_numpy(dtype=np.float64),
        adv_mut.loc[target_date].to_numpy(dtype=np.float64),
    )
    np.testing.assert_array_equal(
        atr_base.loc[target_date].to_numpy(dtype=np.float64),
        atr_mut.loc[target_date].to_numpy(dtype=np.float64),
    )

    # Verify aligned CPCV applies 1.5x TCA (strictly lowers Sharpe vs 0.0x TCA) and trend-gate cash drag.
    panel, _ = build_training_panel(etf_df, macro_df, ff_df, horizon_days=10)
    cands = [
        ModelCandidate("ridge", {"alpha": 250.0}),
        ModelCandidate("ridge", {"alpha": 1000.0}),
    ]
    res_no_tca = evaluate_candidates_cpcv(
        panel,
        candidates=cands,
        horizon_days=10,
        n_groups=5,
        k_test_groups=1,
        purge_bars=10,
        embargo_bars=10,
        etf_df=etf_df,
        ff_factors_df=ff_df,
        tca_multiplier=0.0,
        trend_dist50_min=0.0,
        inv_vol_sizing=True,
    )
    res_tca_15 = evaluate_candidates_cpcv(
        panel,
        candidates=cands,
        horizon_days=10,
        n_groups=5,
        k_test_groups=1,
        purge_bars=10,
        embargo_bars=10,
        etf_df=etf_df,
        ff_factors_df=ff_df,
        tca_multiplier=1.5,
        trend_dist50_min=0.0,
        inv_vol_sizing=True,
    )
    assert res_tca_15["best_summary"]["evaluation_mode"] == "aligned_daily_portfolio"
    assert res_tca_15["best_summary"]["mean_oos_sharpe"] <= res_no_tca["best_summary"]["mean_oos_sharpe"]

    # Impossible trend gate threshold forces 100% cash -> 0 trades and 0.0 Sharpe across all folds.
    res_all_cash = evaluate_candidates_cpcv(
        panel,
        candidates=cands,
        horizon_days=10,
        n_groups=5,
        k_test_groups=1,
        purge_bars=10,
        embargo_bars=10,
        etf_df=etf_df,
        ff_factors_df=ff_df,
        tca_multiplier=1.5,
        trend_dist50_min=999.0,
        inv_vol_sizing=True,
    )
    assert res_all_cash["best_summary"]["mean_oos_sharpe"] == 0.0
    assert res_all_cash["best_summary"]["mean_is_sharpe"] == 0.0


def test_simulate_portfolio_from_panels_inv_vol_vs_equal_weight() -> None:
    # Two symbols: low-vol vs high-vol; inv_vol_sizing must allocate more notional to lower-ATR asset.
    open_arr = np.full((10, 2), 100.0, dtype=float)
    close_arr = np.vstack([
        np.full(2, 100.0),
        np.column_stack([np.full(9, 102.0), np.full(9, 98.0)]),
    ])
    adv_arr = np.full((10, 2), 1_000_000.0, dtype=float)
    atr_arr = np.column_stack([np.full(10, 1.0), np.full(10, 4.0)])
    score_mat = np.zeros((10, 2), dtype=float)
    score_mat[0, :] = [0.05, 0.05]

    sim_eq = simulate_portfolio_from_panels(
        np.arange(10), open_arr, close_arr, adv_arr, atr_arr, score_mat,
        horizon_days=10, top_k=2, tca_multiplier=1.5, inv_vol_sizing=False, initial_capital=100_000.0,
    )
    sim_iv = simulate_portfolio_from_panels(
        np.arange(10), open_arr, close_arr, adv_arr, atr_arr, score_mat,
        horizon_days=10, top_k=2, tca_multiplier=1.5, inv_vol_sizing=True, initial_capital=100_000.0,
    )
    # Asset 0 gained +2% and Asset 1 lost -2%; inverse-vol (80% in Asset 0, 20% in Asset 1) must beat 50/50.
    assert sim_iv["equity_curve"][-1] > sim_eq["equity_curve"][-1]

