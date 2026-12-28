"""
tools/calc/cpcv.py
Hybrid Validation Engine for Quantitative Strategy Research (Stage 5).

Provides:
1. `generate_cpcv_splits` — Combinatorial Purged Cross-Validation (CPCV) boolean masks
   with purging before and embargoing after every contiguous test block (Lopez de Prado 2018).
2. `compute_deflated_sharpe_ratio` — Deflated Sharpe Ratio (DSR) correcting for multiple
   testing selection bias, sample length, skewness, and excess kurtosis
   (Bailey & Lopez de Prado 2014).
3. `compute_pbo` — Probability of Backtest Overfitting (PBO) from paired in-sample and
   out-of-sample performance matrices (Bailey, Borwein, Lopez de Prado & Zhu 2015).
4. `compute_factor_alpha` — Carhart 4-factor OLS regression (`r_strat - RF` on
   `Mkt-RF, SMB, HML, Mom`) returning annualized alpha, OLS & Newey-West HAC t-stats/p-values,
   factor betas, and R-squared.
5. `stationary_block_bootstrap` — Politis & Romano (1994) stationary block bootstrap
   producing 95% confidence intervals on Max Drawdown (%) and annualized Sharpe ratio.
"""

from __future__ import annotations

import itertools
import math
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from scipy.stats import norm, rankdata
import statsmodels.api as sm


_REQUIRED_FF_COLUMNS = ("Mkt-RF", "SMB", "HML", "Mom", "RF")


def generate_cpcv_splits(
    n_obs: int,
    n_groups: int = 10,
    k_test_groups: int = 2,
    purge_bars: int = 5,
    embargo_bars: int = 5,
) -> List[Tuple[np.ndarray, np.ndarray]]:
    """Generate purged and embargoed CPCV `(train_mask, test_mask)` boolean index masks.

    Parameters
    ----------
    n_obs:
        Total number of sequential observations.
    n_groups:
        Number of contiguous chronological groups to partition `[0, n_obs)` into.
    k_test_groups:
        Number of groups placed in the test set per combinatorial split.
        Yields `C(n_groups, k_test_groups)` splits.
    purge_bars:
        Number of training bars removed immediately before each contiguous test block.
    embargo_bars:
        Number of training bars removed immediately after each contiguous test block.

    Returns
    -------
    List[Tuple[np.ndarray, np.ndarray]]
        List of `(train_mask, test_mask)` pairs of boolean arrays shaped `(n_obs,)`.
    """
    if n_groups < 2:
        raise ValueError(f"n_groups must be >= 2, got {n_groups}.")
    if n_obs < n_groups:
        raise ValueError(f"n_obs ({n_obs}) must be >= n_groups ({n_groups}).")
    if not (1 <= k_test_groups < n_groups):
        raise ValueError(
            f"k_test_groups must satisfy 1 <= k_test_groups < n_groups ({n_groups}), got {k_test_groups}."
        )
    if purge_bars < 0 or embargo_bars < 0:
        raise ValueError(
            f"purge_bars ({purge_bars}) and embargo_bars ({embargo_bars}) must be non-negative."
        )

    groups = np.array_split(np.arange(n_obs, dtype=int), n_groups)
    group_bounds = [(int(g[0]), int(g[-1])) for g in groups]

    splits: List[Tuple[np.ndarray, np.ndarray]] = []
    for test_ids in itertools.combinations(range(n_groups), k_test_groups):
        test_mask = np.zeros(n_obs, dtype=bool)
        merged_blocks: List[Tuple[int, int]] = []
        for gid in test_ids:
            start_idx, end_idx = group_bounds[gid]
            test_mask[start_idx : end_idx + 1] = True
            if merged_blocks and start_idx <= merged_blocks[-1][1] + 1:
                merged_blocks[-1] = (merged_blocks[-1][0], end_idx)
            else:
                merged_blocks.append((start_idx, end_idx))

        train_mask = ~test_mask
        for b_start, b_end in merged_blocks:
            if purge_bars > 0 and b_start > 0:
                p_lo = max(0, b_start - purge_bars)
                train_mask[p_lo:b_start] = False
            if embargo_bars > 0 and b_end + 1 < n_obs:
                e_hi = min(n_obs, b_end + 1 + embargo_bars)
                train_mask[b_end + 1 : e_hi] = False

        splits.append((train_mask, test_mask))

    return splits


def compute_deflated_sharpe_ratio(
    observed_sharpe: float,
    n_trials: int,
    n_obs: int,
    skewness: float,
    excess_kurtosis: float,
    *,
    periods_per_year: int = 252,
    trial_sharpe_std: Optional[float] = None,
) -> Dict[str, float]:
    """Compute the Deflated Sharpe Ratio (Bailey & Lopez de Prado, 2014).

    `observed_sharpe` is interpreted as an **annualized** Sharpe ratio (matching
    `walk_forward_backtest.py`), converted internally to per-observation units so the
    Mertens/Lo non-normality variance term operates on the correct return frequency.
    `excess_kurtosis` is Fisher excess kurtosis (0.0 for a Normal distribution).
    """
    if n_obs < 2:
        raise ValueError(f"n_obs must be >= 2, got {n_obs}.")
    if n_trials < 1:
        raise ValueError(f"n_trials must be >= 1, got {n_trials}.")
    if periods_per_year < 1:
        raise ValueError(f"periods_per_year must be >= 1, got {periods_per_year}.")
    if not all(math.isfinite(float(x)) for x in (observed_sharpe, skewness, excess_kurtosis)):
        raise ValueError("observed_sharpe, skewness, and excess_kurtosis must be finite.")

    sqrt_ppy = math.sqrt(float(periods_per_year))
    sr_per_obs = float(observed_sharpe) / sqrt_ppy

    # Note: non-excess kurtosis gamma_4 = excess_kurtosis + 3, so (gamma_4 - 1) / 4 = (excess_kurtosis + 2) / 4.
    var_factor = 1.0 - float(skewness) * sr_per_obs + ((float(excess_kurtosis) + 2.0) / 4.0) * (sr_per_obs ** 2)
    var_factor = max(1e-12, var_factor)
    sr_std_per_obs = math.sqrt(var_factor / float(n_obs - 1))

    if n_trials == 1:
        sr_star_per_obs = 0.0
    else:
        if trial_sharpe_std is not None:
            if not math.isfinite(float(trial_sharpe_std)) or float(trial_sharpe_std) < 0.0:
                raise ValueError(f"trial_sharpe_std must be finite and >= 0, got {trial_sharpe_std}.")
            null_trial_std_per_obs = float(trial_sharpe_std) / sqrt_ppy
        else:
            # Under H0 (SR = 0), sampling std of per-period Sharpe estimator is 1 / sqrt(T - 1).
            null_trial_std_per_obs = 1.0 / math.sqrt(float(n_obs - 1))

        euler_gamma = float(np.euler_gamma)
        z_a = float(norm.ppf(1.0 - 1.0 / float(n_trials)))
        z_b = float(norm.ppf(1.0 - 1.0 / (float(n_trials) * math.e)))
        sr_star_per_obs = null_trial_std_per_obs * ((1.0 - euler_gamma) * z_a + euler_gamma * z_b)

    z_stat = (sr_per_obs - sr_star_per_obs) / sr_std_per_obs
    dsr = float(norm.cdf(z_stat))
    psr_zero = float(norm.cdf(sr_per_obs / sr_std_per_obs))

    return {
        "dsr": dsr,
        "observed_sharpe": float(observed_sharpe),
        "expected_max_sharpe": float(sr_star_per_obs * sqrt_ppy),
        "sr_star_per_obs": float(sr_star_per_obs),
        "psr_zero": psr_zero,
        "z_stat": float(z_stat),
        "sr_std_error_annualized": float(sr_std_per_obs * sqrt_ppy),
        "n_trials": float(n_trials),
        "n_obs": float(n_obs),
    }


def compute_pbo(is_scores: np.ndarray, oos_scores: np.ndarray) -> float:
    """Compute Probability of Backtest Overfitting (PBO) via CSCV/CPCV relative OOS rank.

    Accepts paired arrays shaped `(n_splits, n_configs)` (or 1D `(n_configs,)` for a single split).
    For each split, picks the config maximizing `is_scores`, computes its relative OOS rank
    `omega = rank / (M + 1)`, and transforms via `logit(omega) = ln(omega / (1 - omega))`.
    Returns the fraction of splits where `logit <= 0` (optimal IS config finishes at or below
    the OOS median).
    """
    is_arr = np.asarray(is_scores, dtype=float)
    oos_arr = np.asarray(oos_scores, dtype=float)
    if is_arr.shape != oos_arr.shape:
        raise ValueError(f"is_scores shape {is_arr.shape} does not match oos_scores shape {oos_arr.shape}.")
    if is_arr.ndim == 1:
        is_arr = is_arr.reshape(1, -1)
        oos_arr = oos_arr.reshape(1, -1)
    elif is_arr.ndim != 2:
        raise ValueError(f"is_scores and oos_scores must be 1D or 2D arrays, got ndim={is_arr.ndim}.")

    n_splits, n_configs = is_arr.shape
    if n_splits < 1 or n_configs < 2:
        raise ValueError(f"compute_pbo requires >= 1 split and >= 2 configs, got {is_arr.shape}.")
    if not (np.all(np.isfinite(is_arr)) and np.all(np.isfinite(oos_arr))):
        raise ValueError("is_scores and oos_scores must contain only finite values.")

    overfit_count = 0
    denom = float(n_configs + 1)
    for s_idx in range(n_splits):
        best_cfg = int(np.argmax(is_arr[s_idx]))
        oos_ranks = rankdata(oos_arr[s_idx], method="average")
        omega = float(oos_ranks[best_cfg]) / denom
        logit = math.log(omega / (1.0 - omega))
        if logit <= 0.0:
            overfit_count += 1

    return float(overfit_count) / float(n_splits)


def _normalize_date_index(idx: pd.Index | pd.Series) -> pd.DatetimeIndex:
    dt_idx = pd.DatetimeIndex(pd.to_datetime(idx))
    if dt_idx.tz is not None:
        dt_idx = dt_idx.tz_convert(None)
    return dt_idx.normalize()


def compute_factor_alpha(
    strategy_daily_returns: pd.Series,
    ff_factors_df: pd.DataFrame,
    *,
    periods_per_year: int = 252,
    hac_maxlags: int = 5,
) -> Dict[str, float]:
    """Run Carhart 4-factor OLS regression of `r_strat - RF` on `Mkt-RF, SMB, HML, Mom`.

    Returns annualized `alpha_pct`, OLS `alpha_tstat` and `alpha_pvalue`, Newey-West HAC
    diagnostics (`alpha_tstat_hac`, `alpha_pvalue_hac`), factor betas, `r_squared`,
    `adj_r_squared`, and overlapping observation count `n_obs`.
    """
    if not isinstance(strategy_daily_returns, pd.Series) or strategy_daily_returns.empty:
        raise ValueError("strategy_daily_returns must be a non-empty pandas Series.")
    if not isinstance(ff_factors_df, pd.DataFrame) or ff_factors_df.empty:
        raise ValueError("ff_factors_df must be a non-empty pandas DataFrame.")

    missing = [col for col in _REQUIRED_FF_COLUMNS if col not in ff_factors_df.columns]
    if missing:
        raise ValueError(f"ff_factors_df is missing required columns: {missing}.")

    strat = pd.to_numeric(strategy_daily_returns, errors="coerce").copy()
    strat.index = _normalize_date_index(strat.index)
    strat = strat.sort_index()
    strat = strat[~strat.index.duplicated(keep="last")].rename("r_strat")

    factors = ff_factors_df.copy()
    if "date" in factors.columns:
        factors.index = _normalize_date_index(factors["date"])
    elif isinstance(factors.index, pd.DatetimeIndex):
        factors.index = _normalize_date_index(factors.index)
    else:
        raise ValueError("ff_factors_df must have a 'date' column or DatetimeIndex.")
    factors = factors.sort_index()
    factors = factors[~factors.index.duplicated(keep="last")]
    factors = factors[list(_REQUIRED_FF_COLUMNS)].apply(pd.to_numeric, errors="coerce")

    joined = pd.concat([strat, factors], axis=1, join="inner").replace([np.inf, -np.inf], np.nan).dropna()
    n_obs = len(joined)
    if n_obs < 10:
        raise ValueError(f"Insufficient overlapping return/factor observations ({n_obs}; need >= 10).")

    y = joined["r_strat"] - joined["RF"]
    x_cols = ["Mkt-RF", "SMB", "HML", "Mom"]
    x_mat = sm.add_constant(joined[x_cols], has_constant="add")
    model = sm.OLS(y, x_mat)
    fit = model.fit()

    names = list(model.exog_names)
    c_idx = names.index("const")
    m_idx = names.index("Mkt-RF")
    s_idx = names.index("SMB")
    h_idx = names.index("HML")
    mom_idx = names.index("Mom")

    alpha_daily = float(np.asarray(fit.params)[c_idx])
    alpha_tstat = float(np.asarray(fit.tvalues)[c_idx])
    alpha_pvalue = float(np.asarray(fit.pvalues)[c_idx])

    eff_lags = max(1, min(int(hac_maxlags), n_obs - 6))
    hac_fit = fit.get_robustcov_results(cov_type="HAC", maxlags=eff_lags)
    alpha_tstat_hac = float(np.asarray(hac_fit.tvalues)[c_idx])
    alpha_pvalue_hac = float(np.asarray(hac_fit.pvalues)[c_idx])

    return {
        "alpha_pct": float(alpha_daily * float(periods_per_year) * 100.0),
        "alpha_tstat": alpha_tstat,
        "alpha_pvalue": alpha_pvalue,
        "alpha_tstat_hac": alpha_tstat_hac,
        "alpha_pvalue_hac": alpha_pvalue_hac,
        "mkt_beta": float(np.asarray(fit.params)[m_idx]),
        "smb_beta": float(np.asarray(fit.params)[s_idx]),
        "hml_beta": float(np.asarray(fit.params)[h_idx]),
        "mom_beta": float(np.asarray(fit.params)[mom_idx]),
        "r_squared": float(fit.rsquared),
        "adj_r_squared": float(fit.rsquared_adj),
        "n_obs": float(n_obs),
    }


def stationary_block_bootstrap(
    daily_returns: np.ndarray,
    block_size: int = 15,
    n_boot: int = 2000,
    seed: int = 42,
    *,
    risk_free_rate_annual: float = 0.0,
    periods_per_year: int = 252,
) -> Dict[str, float]:
    """Run Politis & Romano (1994) stationary block bootstrap for Max Drawdown and Sharpe 95% CIs.

    Expected geometric block length is `block_size` (restart probability `1 / block_size`).
    Max Drawdown values are returned as negative percentages (matching `walk_forward_backtest.py`).
    """
    arr = np.asarray(daily_returns, dtype=float).reshape(-1)
    n_obs = int(arr.size)
    if n_obs < 2:
        raise ValueError(f"daily_returns must contain at least 2 observations, got {n_obs}.")
    if not np.all(np.isfinite(arr)):
        raise ValueError("daily_returns must contain only finite values.")
    if block_size < 1:
        raise ValueError(f"block_size must be >= 1, got {block_size}.")
    if n_boot < 1:
        raise ValueError(f"n_boot must be >= 1, got {n_boot}.")
    if periods_per_year < 1:
        raise ValueError(f"periods_per_year must be >= 1, got {periods_per_year}.")

    sqrt_ppy = math.sqrt(float(periods_per_year))
    rf_daily = float(risk_free_rate_annual) / float(periods_per_year)

    # Point estimates on original series
    orig_eq = np.cumprod(np.maximum(1e-9, 1.0 + arr))
    orig_peaks = np.maximum(1.0, np.maximum.accumulate(orig_eq))
    orig_mdd = float(np.min((orig_eq - orig_peaks) / orig_peaks) * 100.0)
    orig_std = float(np.std(arr, ddof=1))
    orig_sr = float((np.mean(arr - rf_daily) / orig_std) * sqrt_ppy) if orig_std > 1e-12 else 0.0

    rng = np.random.default_rng(int(seed))
    p_restart = 1.0 / float(block_size)
    boot_mdd = np.empty(n_boot, dtype=float)
    boot_sr = np.empty(n_boot, dtype=float)

    chunk_cap = 2 * 1024 * 1024
    chunk_size = max(1, min(n_boot, chunk_cap // n_obs))

    pos = 0
    while pos < n_boot:
        b_n = min(chunk_size, n_boot - pos)
        starts = rng.integers(0, n_obs, size=(b_n, n_obs), dtype=np.int64)
        restart = rng.random(size=(b_n, n_obs)) < p_restart
        restart[:, 0] = True

        idx = np.empty((b_n, n_obs), dtype=np.int64)
        idx[:, 0] = starts[:, 0]
        for t in range(1, n_obs):
            idx[:, t] = np.where(restart[:, t], starts[:, t], (idx[:, t - 1] + 1) % n_obs)

        sample = arr[idx]
        means = np.mean(sample - rf_daily, axis=1)
        stds = np.std(sample, axis=1, ddof=1)
        boot_sr[pos : pos + b_n] = np.where(stds > 1e-12, (means / stds) * sqrt_ppy, 0.0)

        eq = np.cumprod(np.maximum(1e-9, 1.0 + sample), axis=1)
        peaks = np.maximum(1.0, np.maximum.accumulate(eq, axis=1))
        boot_mdd[pos : pos + b_n] = np.min((eq - peaks) / peaks, axis=1) * 100.0
        pos += b_n

    mdd_lo, mdd_hi = np.percentile(boot_mdd, [2.5, 97.5])
    sr_lo, sr_hi = np.percentile(boot_sr, [2.5, 97.5])

    return {
        "max_drawdown_pct_point": orig_mdd,
        "max_drawdown_pct_ci_low": float(mdd_lo),
        "max_drawdown_pct_ci_high": float(mdd_hi),
        "max_drawdown_pct_median": float(np.median(boot_mdd)),
        "sharpe_point": orig_sr,
        "sharpe_ci_low": float(sr_lo),
        "sharpe_ci_high": float(sr_hi),
        "sharpe_median": float(np.median(boot_sr)),
        "block_size": float(block_size),
        "n_boot": float(n_boot),
        "n_obs": float(n_obs),
        "seed": float(seed),
    }
