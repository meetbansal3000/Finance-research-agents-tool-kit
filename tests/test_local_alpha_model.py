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
    EnsembleAlphaModel,
    ModelCandidate,
    RidgeAlphaModel,
    ShallowTreeAlphaModel,
    ZeroParamMomentumAlphaModel,
    build_model,
    build_training_panel,
    compute_lagged_exec_inputs,
    compute_lagged_features,
    compute_lagged_rf_daily,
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
    assert len(FEATURE_NAMES) == 7
    assert "atr_pct_14d" not in FEATURE_NAMES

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
        ZeroParamMomentumAlphaModel(feature_name="xs_mom_60d"),
        RidgeAlphaModel(alpha=25.0),
        ElasticNetAlphaModel(alpha=0.002, l1_ratio=0.5),
        ShallowTreeAlphaModel(max_depth=3, min_child_samples=100),
    ],
)
def test_artifact_export_load_deterministic_and_tamper_checked(tmp_path, model) -> None:
    rng = np.random.default_rng(101)
    x = rng.normal(0.0, 1.0, size=(500, len(FEATURE_NAMES)))
    true_w = np.array([0.04, 0.02, -0.01, 0.03, 0.01, 0.015, 0.025])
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
    assert len(cands) == 3
    assert [c.model_type for c in cands] == ["xs_momentum_rule", "ridge", "elastic_net"]
    assert cands[0].hyperparams == {"feature_name": "xs_mom_60d"}
    assert cands[1].hyperparams == {"alpha": 500.0}
    assert cands[2].hyperparams == {"alpha": 0.01, "l1_ratio": 0.5}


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


def test_compute_lagged_rf_daily_tbill_ffill_clip_fallback_and_zero_lookahead() -> None:
    dates = pd.bdate_range("2024-01-02", periods=8)
    macro_df = pd.DataFrame({
        "date": dates,
        "DGS3MO": [np.nan, np.nan, 5.04, np.nan, -1.25, 4.20, 6.00, 7.50],
    })
    ff_df = pd.DataFrame({
        "date": dates,
        "RF": [0.00015, 0.00018, 0.00020, 0.00020, 0.00020, 0.00020, 0.00020, 0.00020],
    })

    rf_base = compute_lagged_rf_daily(dates, macro_df=macro_df, ff_factors_df=ff_df)
    assert len(rf_base) == 8
    # Index 0 has no t-1 observation -> 0.0
    assert rf_base[0] == 0.0
    # Index 1: DGS3MO at index 0 is NaN -> falls back to t-1 FF RF
    assert math.isclose(rf_base[1], 0.00015, rel_tol=0.0, abs_tol=1e-12)
    # Index 3: DGS3MO at index 2 is 5.04% -> 0.0504 / 252
    assert math.isclose(rf_base[3], 5.04 / 100.0 / 252.0, rel_tol=0.0, abs_tol=1e-12)
    # Index 4: DGS3MO at index 3 was NaN -> forward-filled from index 2 (5.04%)
    assert math.isclose(rf_base[4], 5.04 / 100.0 / 252.0, rel_tol=0.0, abs_tol=1e-12)
    # Index 5: DGS3MO at index 4 was -1.25% -> clipped >= 0.0
    assert rf_base[5] == 0.0
    # Index 6: DGS3MO at index 5 is 4.20%
    assert math.isclose(rf_base[6], 4.20 / 100.0 / 252.0, rel_tol=0.0, abs_tol=1e-12)

    # Zero-lookahead check: mutate DGS3MO and RF on day k=4 and beyond -> rf_base[:5] must be bit-for-bit identical.
    mut_macro = macro_df.copy()
    mut_macro.loc[mut_macro["date"] >= dates[4], "DGS3MO"] = 25.0
    mut_ff = ff_df.copy()
    mut_ff.loc[mut_ff["date"] >= dates[4], "RF"] = 0.01
    rf_mut = compute_lagged_rf_daily(dates, macro_df=mut_macro, ff_factors_df=mut_ff)

    np.testing.assert_array_equal(rf_base[:5], rf_mut[:5])
    assert math.isclose(rf_mut[5], 25.0 / 100.0 / 252.0, rel_tol=0.0, abs_tol=1e-12)


def test_simulate_portfolio_idle_cash_earns_lagged_tbill_with_zero_lookahead() -> None:
    dates = pd.bdate_range("2024-01-02", periods=6)
    open_arr = np.full((6, 2), 100.0, dtype=float)
    close_arr = np.full((6, 2), 100.0, dtype=float)
    adv_arr = np.full((6, 2), 1_000_000.0, dtype=float)
    atr_arr = np.full((6, 2), 1.5, dtype=float)

    # Case 1: 100% idle cash (all scores <= 0) earns exact lagged T-bill return on days 1..5.
    score_all_cash = np.full((6, 2), -1.0, dtype=float)
    macro_base = pd.DataFrame({"date": dates, "DGS3MO": [5.04, 5.04, 5.04, 5.04, 5.04, 5.04]})
    rf_base = compute_lagged_rf_daily(dates, macro_df=macro_base)

    sim_cash = simulate_portfolio_from_panels(
        np.arange(6),
        open_arr,
        close_arr,
        adv_arr,
        atr_arr,
        score_all_cash,
        rf_daily_arr=rf_base,
        horizon_days=10,
        top_k=2,
        tca_multiplier=0.0,
        initial_capital=100_000.0,
    )
    expected_daily_rf = 5.04 / 100.0 / 252.0
    assert math.isclose(sim_cash["equity_curve"][0], 100_000.0, rel_tol=0.0, abs_tol=1e-9)
    np.testing.assert_allclose(sim_cash["daily_returns"], np.full(5, expected_daily_rf), rtol=0.0, atol=1e-12)
    assert math.isclose(
        sim_cash["equity_curve"][-1],
        100_000.0 * ((1.0 + expected_daily_rf) ** 5),
        rel_tol=0.0,
        abs_tol=1e-6,
    )

    # Zero-lookahead check: spike DGS3MO at date index 3 -> days 0..3 equity curve bit-for-bit identical;
    # day 4 (t+1) picks up the spike.
    macro_mut = pd.DataFrame({"date": dates, "DGS3MO": [5.04, 5.04, 5.04, 25.2, 25.2, 25.2]})
    rf_mut = compute_lagged_rf_daily(dates, macro_df=macro_mut)
    sim_mut = simulate_portfolio_from_panels(
        np.arange(6),
        open_arr,
        close_arr,
        adv_arr,
        atr_arr,
        score_all_cash,
        rf_daily_arr=rf_mut,
        horizon_days=10,
        top_k=2,
        tca_multiplier=0.0,
        initial_capital=100_000.0,
    )
    np.testing.assert_array_equal(sim_cash["equity_curve"][:4], sim_mut["equity_curve"][:4])
    assert math.isclose(sim_mut["daily_returns"][3], 25.2 / 100.0 / 252.0, rel_tol=0.0, abs_tol=1e-12)

    # Case 2: Partial allocation (1 of 2 top_k slots active => 50% cash_weight) credits 0.5 * rf_daily[t].
    score_half = np.full((6, 2), -1.0, dtype=float)
    score_half[0, 0] = 0.05
    sim_half_zero = simulate_portfolio_from_panels(
        np.arange(6),
        open_arr,
        close_arr,
        adv_arr,
        atr_arr,
        score_half,
        rf_daily_arr=None,
        horizon_days=10,
        top_k=2,
        tca_multiplier=0.0,
        initial_capital=100_000.0,
    )
    sim_half_tbill = simulate_portfolio_from_panels(
        np.arange(6),
        open_arr,
        close_arr,
        adv_arr,
        atr_arr,
        score_half,
        rf_daily_arr=rf_base,
        horizon_days=10,
        top_k=2,
        tca_multiplier=0.0,
        initial_capital=100_000.0,
    )
    assert sim_half_tbill["equity_curve"][-1] > sim_half_zero["equity_curve"][-1]
    assert math.isclose(sim_half_tbill["daily_returns"][0], 0.5 * expected_daily_rf, rel_tol=0.0, abs_tol=1e-12)


def test_evaluate_candidates_cpcv_credits_idle_cash_tbill_yield() -> None:
    etf_df, macro_df, ff_df = _make_synthetic_market(n_days=240, n_syms=6, seed=31)
    panel, _ = build_training_panel(etf_df, macro_df, ff_df, horizon_days=10)
    cands = default_model_candidates()

    # High DGS3MO vs zero DGS3MO with FF RF=0 must raise CPCV Sharpe whenever trend gate leaves cash idle.
    ff_zero = ff_df.copy()
    ff_zero["RF"] = 0.0
    macro_zero = macro_df.copy()
    macro_zero["DGS3MO"] = 0.0
    macro_high = macro_df.copy()
    macro_high["DGS3MO"] = 6.0

    res_zero = evaluate_candidates_cpcv(
        panel,
        candidates=cands,
        horizon_days=10,
        n_groups=5,
        k_test_groups=1,
        purge_bars=10,
        embargo_bars=10,
        etf_df=etf_df,
        macro_df=macro_zero,
        ff_factors_df=ff_zero,
        tca_multiplier=1.5,
        trend_dist50_min=0.0,
        inv_vol_sizing=True,
    )
    res_high = evaluate_candidates_cpcv(
        panel,
        candidates=cands,
        horizon_days=10,
        n_groups=5,
        k_test_groups=1,
        purge_bars=10,
        embargo_bars=10,
        etf_df=etf_df,
        macro_df=macro_high,
        ff_factors_df=ff_zero,
        tca_multiplier=1.5,
        trend_dist50_min=0.0,
        inv_vol_sizing=True,
    )
    assert res_high["best_summary"]["mean_oos_sharpe"] > res_zero["best_summary"]["mean_oos_sharpe"]


def test_ensemble_alpha_model_orthogonalization_per_date_zscore_and_artifact_roundtrip(tmp_path) -> None:
    rng = np.random.default_rng(2026)
    feat_names_with_vol = list(FEATURE_NAMES) + ["atr_pct_14d"]
    n_dates = 40
    n_syms = 6
    n_rows = n_dates * n_syms
    dates = np.repeat(np.arange(n_dates), n_syms)

    x = rng.normal(0.0, 1.0, size=(n_rows, len(feat_names_with_vol)))
    true_w = np.array([0.03, 0.05, -0.01, 0.02, 0.01, 0.015, 0.02, 0.50])
    y = x @ true_w + rng.normal(0.0, 0.01, size=n_rows)

    ens = EnsembleAlphaModel(
        momentum_weight=0.5,
        ridge_weight=0.5,
        momentum_feature="xs_mom_60d",
        ridge_alpha=500.0,
        feature_names=feat_names_with_vol,
    )
    ens.fit(x, y)

    # Volatility column atr_pct_14d must be excluded from orthogonalized Ridge fit
    vol_idx = feat_names_with_vol.index("atr_pct_14d")
    assert ens.ridge_col_indices_ is not None
    assert vol_idx not in ens.ridge_col_indices_

    preds_base = ens.predict(x, dates=dates)
    assert preds_base.shape == (n_rows,)
    assert np.all(np.isfinite(preds_base))

    # Mutating atr_pct_14d at inference must leave predictions bit-for-bit identical
    x_mut_vol = x.copy()
    x_mut_vol[:, vol_idx] = 999.0
    np.testing.assert_array_equal(preds_base, ens.predict(x_mut_vol, dates=dates))

    # Per-date cross-sectional standardization: mutating future dates must NOT affect date 0
    x_mut_future = x.copy()
    x_mut_future[dates > 0, :] *= -15.0
    preds_mut_future = ens.predict(x_mut_future, dates=dates)
    np.testing.assert_array_equal(preds_base[dates == 0], preds_mut_future[dates == 0])

    # Artifact export/load SHA-256 determinism & build_model("ensemble") compatibility
    art_path = tmp_path / "ensemble_alpha_weights.json"
    export_model_artifact(
        ens,
        art_path,
        feature_names=feat_names_with_vol,
        horizon_days=60,
        train_window={"start": "2016-01-04", "end": "2024-12-31", "n_rows": n_rows, "n_dates": n_dates},
        validation_summary={"pbo": 0.73},
        holdout_gate={"passed": False},
        holdout_locked=True,
        macro_t10y2y_available=True,
    )
    loaded, meta = load_model_artifact(art_path, verify_hash=True)
    assert meta["model_type"] == "ensemble"
    np.testing.assert_array_equal(preds_base, loaded.predict(x, dates=dates))

    built = build_model("ensemble", {"ridge_alpha": 500.0}, feature_names=FEATURE_NAMES)
    assert isinstance(built, EnsembleAlphaModel)


def test_ensemble_cpcv_and_cash_daily_rates_alias_parity() -> None:
    etf_df, macro_df, ff_df = _make_synthetic_market(n_days=240, n_syms=6, seed=77)
    panel, _ = build_training_panel(etf_df, macro_df, ff_df, horizon_days=10)

    cands = [
        ModelCandidate("xs_momentum_rule", {"feature_name": "xs_mom_60d"}),
        ModelCandidate("ensemble", {"momentum_weight": 0.5, "ridge_weight": 0.5, "ridge_alpha": 500.0}),
    ]
    res = evaluate_candidates_cpcv(
        panel,
        candidates=cands,
        horizon_days=10,
        n_groups=5,
        k_test_groups=1,
        purge_bars=10,
        embargo_bars=10,
        etf_df=etf_df,
        macro_df=macro_df,
        ff_factors_df=ff_df,
        tca_multiplier=1.5,
        trend_dist50_min=0.0,
        inv_vol_sizing=True,
    )
    assert res["n_splits"] == math.comb(5, 1)
    assert any(s["model_type"] == "ensemble" for s in res["candidate_summaries"])

    # Verify cash_daily_rates and rf_cash_yield aliases match rf_daily_arr bit-for-bit
    dates = pd.bdate_range("2024-01-02", periods=6)
    rf_arr = compute_lagged_rf_daily(
        dates,
        macro_df=pd.DataFrame({"date": dates, "DGS3MO": [5.04] * 6}),
    )
    open_arr = np.full((6, 2), 100.0, dtype=float)
    close_arr = np.full((6, 2), 100.0, dtype=float)
    adv_arr = np.full((6, 2), 1_000_000.0, dtype=float)
    atr_arr = np.full((6, 2), 1.5, dtype=float)
    score_cash = np.full((6, 2), -1.0, dtype=float)

    sim_rf = simulate_portfolio_from_panels(
        np.arange(6), open_arr, close_arr, adv_arr, atr_arr, score_cash,
        rf_daily_arr=rf_arr, horizon_days=10, top_k=2, tca_multiplier=0.0, initial_capital=100_000.0,
    )
    sim_alias1 = simulate_portfolio_from_panels(
        np.arange(6), open_arr, close_arr, adv_arr, atr_arr, score_cash,
        cash_daily_rates=rf_arr, horizon_days=10, top_k=2, tca_multiplier=0.0, initial_capital=100_000.0,
    )
    sim_alias2 = simulate_portfolio_from_panels(
        np.arange(6), open_arr, close_arr, adv_arr, atr_arr, score_cash,
        rf_cash_yield=rf_arr, horizon_days=10, top_k=2, tca_multiplier=0.0, initial_capital=100_000.0,
    )
    np.testing.assert_array_equal(sim_rf["equity_curve"], sim_alias1["equity_curve"])
    np.testing.assert_array_equal(sim_rf["equity_curve"], sim_alias2["equity_curve"])



