"""
Markowitz Portfolio Optimization Engine (Fast-Path Quant Module).
Supports sample and Ledoit-Wolf (2004) shrinkage covariance, bounded box
constraints, optional AI agent view blending, analytical SLSQP efficient
frontier, and vectorized Monte Carlo simulation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Literal, Optional, Tuple

import numpy as np
import pandas as pd
from scipy.optimize import minimize

TRADING_DAYS_PER_YEAR = 252


@dataclass(frozen=True)
class PortfolioPoint:
    weights: Dict[str, float]
    expected_return: float
    volatility: float
    sharpe_ratio: float


@dataclass
class MarkowitzResult:
    tickers: List[str]
    expected_returns: pd.Series
    covariance_matrix: pd.DataFrame
    correlation_matrix: pd.DataFrame
    cov_method: str
    shrinkage_intensity: Optional[float]
    risk_free_rate: float
    simulations: pd.DataFrame
    efficient_frontier: pd.DataFrame
    min_vol_portfolio: PortfolioPoint
    max_sharpe_portfolio: PortfolioPoint


def ledoit_wolf_covariance(returns: np.ndarray) -> Tuple[np.ndarray, float]:
    """
    Ledoit & Wolf (2004) analytical shrinkage estimator toward the scaled
    identity matrix F = (tr(S)/N) * I.

    Parameters
    ----------
    returns : np.ndarray, shape (T, N)
        Daily simple returns matrix.

    Returns
    -------
    shrunk_cov : np.ndarray, shape (N, N)
        Daily shrunk covariance matrix (symmetric, positive semi-definite).
    shrinkage : float
        Optimal shrinkage intensity delta in [0, 1].
    """
    t_obs, n_assets = returns.shape
    x = returns - returns.mean(axis=0, keepdims=True)
    sample_cov = (x.T @ x) / t_obs
    mu_target = float(np.trace(sample_cov)) / n_assets
    target = mu_target * np.eye(n_assets)

    delta_sq = float(np.sum((sample_cov - target) ** 2)) / n_assets
    if delta_sq < 1e-16:
        return 0.5 * (sample_cov + sample_cov.T), 0.0

    row_norms_sq = np.sum(x ** 2, axis=1)
    quad_forms = np.sum((x @ sample_cov) * x, axis=1)
    s_frob_sq = float(np.sum(sample_cov ** 2))
    beta_bar_sq = float(np.mean(row_norms_sq ** 2 - 2.0 * quad_forms + s_frob_sq)) / (n_assets * t_obs)
    beta_sq = min(beta_bar_sq, delta_sq)

    shrinkage = float(np.clip(beta_sq / delta_sq, 0.0, 1.0))
    shrunk = shrinkage * target + (1.0 - shrinkage) * sample_cov
    shrunk = 0.5 * (shrunk + shrunk.T)
    return shrunk, shrinkage


def _project_bounded_simplex(
    weights: np.ndarray,
    min_weight: float,
    max_weight: float,
    tol: float = 1e-10,
    max_iter: int = 200,
) -> np.ndarray:
    """
    Euclidean projection onto {w : sum(w) = 1, min_weight <= w_i <= max_weight}
    using bisection on the Lagrange multiplier. Supports 1D (N,) or 2D (M, N).
    """
    is_1d = weights.ndim == 1
    w_mat = np.atleast_2d(weights).astype(float)
    lo = np.min(w_mat - max_weight, axis=1, keepdims=True) - 1.0
    hi = np.max(w_mat - min_weight, axis=1, keepdims=True) + 1.0

    for _ in range(max_iter):
        mid = 0.5 * (lo + hi)
        proj = np.clip(w_mat - mid, min_weight, max_weight)
        s = np.sum(proj, axis=1, keepdims=True)
        if np.max(np.abs(s - 1.0)) < tol:
            w_mat = proj
            break
        lo = np.where(s > 1.0, mid, lo)
        hi = np.where(s <= 1.0, mid, hi)
    else:
        w_mat = np.clip(w_mat - 0.5 * (lo + hi), min_weight, max_weight)

    return w_mat[0] if is_1d else w_mat


def _sample_bounded_weights(
    n_assets: int,
    n_simulations: int,
    min_weight: float,
    max_weight: float,
    seed: int = 42,
) -> np.ndarray:
    """
    Sample diverse feasible portfolios using a mixture of Dirichlet concentrations
    (concentrated, uniform, dispersed) projected onto the bounded simplex.
    """
    rng = np.random.default_rng(seed)
    n1 = n_simulations // 3
    n2 = n_simulations // 3
    n3 = n_simulations - n1 - n2

    w1 = rng.dirichlet(np.full(n_assets, 0.35), size=n1)
    w2 = rng.dirichlet(np.full(n_assets, 1.0), size=n2)
    w3 = rng.dirichlet(np.full(n_assets, 2.5), size=n3)
    raw = np.vstack([w1, w2, w3])

    if min_weight == 0.0 and max_weight == 1.0:
        return raw
    return _project_bounded_simplex(raw, min_weight, max_weight)


def run_markowitz_optimization(
    prices: pd.DataFrame,
    risk_free_rate: float = 0.04,
    n_simulations: int = 10000,
    min_weight: float = 0.0,
    max_weight: float = 1.0,
    cov_method: Literal["sample", "ledoit_wolf"] = "ledoit_wolf",
    agent_views: Optional[Dict[str, float]] = None,
    view_confidence: float = 0.3,
    frontier_points: int = 50,
    seed: int = 42,
) -> MarkowitzResult:
    """
    Compute Markowitz Efficient Frontier, Global Minimum Volatility (GMV),
    and Maximum Sharpe Ratio (Tangency) portfolios.

    Parameters
    ----------
    prices : pd.DataFrame
        Adjusted close prices indexed by Date with ticker symbols as columns.
    risk_free_rate : float
        Annualized risk-free rate (e.g., 0.04 for 4%).
    n_simulations : int
        Number of Monte Carlo random portfolios to simulate.
    min_weight, max_weight : float
        Per-asset box constraints (long-only: 0 <= min_weight <= max_weight <= 1).
    cov_method : {"sample", "ledoit_wolf"}
        Covariance estimator. "ledoit_wolf" is recommended for out-of-sample stability.
    agent_views : dict[str, float] | None
        Optional annualized return expectations from AI research agents to blend
        with historical mean returns via confidence weight `view_confidence`.
    view_confidence : float
        Blending weight tau in [0, 1] applied to `agent_views`.
    frontier_points : int
        Number of analytical points along the upper efficient frontier.
    seed : int
        Random seed for reproducible Monte Carlo sampling.
    """
    if not isinstance(prices, pd.DataFrame) or prices.shape[1] < 2:
        raise ValueError("prices must be a DataFrame with at least 2 asset columns.")

    clean_prices = prices.dropna(how="any").sort_index().astype(float)
    if len(clean_prices) < 30:
        raise ValueError(f"Need at least 30 overlapping price observations, got {len(clean_prices)}.")

    tickers = list(clean_prices.columns)
    n_assets = len(tickers)

    if min_weight < 0.0 or max_weight > 1.0 or min_weight > max_weight:
        raise ValueError("Require 0.0 <= min_weight <= max_weight <= 1.0.")
    if n_assets * min_weight > 1.000000001 or n_assets * max_weight < 0.999999999:
        raise ValueError(
            f"Infeasible weight bounds: {n_assets} assets with [{min_weight}, {max_weight}] cannot sum to 1."
        )

    daily_returns = clean_prices.pct_change().dropna()
    mu_vec = daily_returns.mean().to_numpy(dtype=float) * TRADING_DAYS_PER_YEAR

    if agent_views:
        tau = float(np.clip(view_confidence, 0.0, 1.0))
        for idx, ticker in enumerate(tickers):
            if ticker in agent_views and np.isfinite(agent_views[ticker]):
                mu_vec[idx] = (1.0 - tau) * mu_vec[idx] + tau * float(agent_views[ticker])

    if cov_method == "ledoit_wolf":
        cov_daily, shrinkage = ledoit_wolf_covariance(daily_returns.to_numpy(dtype=float))
        cov_ann = cov_daily * TRADING_DAYS_PER_YEAR
    elif cov_method == "sample":
        cov_ann = daily_returns.cov(ddof=1).to_numpy(dtype=float) * TRADING_DAYS_PER_YEAR
        shrinkage = None
    else:
        raise ValueError("cov_method must be 'sample' or 'ledoit_wolf'.")

    cov_ann = 0.5 * (cov_ann + cov_ann.T) + 1e-12 * np.eye(n_assets)
    std_ann = np.sqrt(np.diag(cov_ann))
    corr_mat = cov_ann / np.outer(std_ann, std_ann)
    np.fill_diagonal(corr_mat, 1.0)

    bounds = [(min_weight, max_weight)] * n_assets
    w_equal = np.full(n_assets, 1.0 / n_assets)
    sum_constraint = {
        "type": "eq",
        "fun": lambda w: float(np.sum(w) - 1.0),
        "jac": lambda w: np.ones(n_assets),
    }

    def portfolio_stats(w: np.ndarray) -> Tuple[float, float, float]:
        ret = float(w @ mu_vec)
        vol = float(np.sqrt(max(float(w @ cov_ann @ w), 1e-16)))
        sharpe = (ret - risk_free_rate) / vol
        return ret, vol, sharpe

    gmv_res = minimize(
        fun=lambda w: 0.5 * float(w @ cov_ann @ w),
        x0=w_equal,
        jac=lambda w: cov_ann @ w,
        method="SLSQP",
        bounds=bounds,
        constraints=[sum_constraint],
        options={"ftol": 1e-12, "maxiter": 500},
    )
    if not gmv_res.success:
        raise RuntimeError(f"GMV optimization failed: {gmv_res.message}")

    w_gmv = _project_bounded_simplex(gmv_res.x, min_weight, max_weight)
    gmv_ret, gmv_vol, gmv_sharpe = portfolio_stats(w_gmv)
    min_vol_pt = PortfolioPoint(
        weights={t: float(w) for t, w in zip(tickers, w_gmv)},
        expected_return=gmv_ret,
        volatility=gmv_vol,
        sharpe_ratio=gmv_sharpe,
    )

    def neg_sharpe(w: np.ndarray) -> float:
        ret, vol, _ = portfolio_stats(w)
        return -(ret - risk_free_rate) / vol

    top_idx = int(np.argmax(mu_vec))
    w_top = np.full(n_assets, min_weight)
    w_top[top_idx] = max_weight
    w_top = _project_bounded_simplex(w_top, min_weight, max_weight)

    best_sharpe_w = w_gmv
    best_sharpe_val = gmv_sharpe
    for init_w in (w_equal, w_gmv, w_top):
        res = minimize(
            fun=neg_sharpe,
            x0=init_w,
            method="SLSQP",
            bounds=bounds,
            constraints=[sum_constraint],
            options={"ftol": 1e-12, "maxiter": 500},
        )
        if not res.success:
            continue
        cand_w = _project_bounded_simplex(res.x, min_weight, max_weight)
        _, _, cand_s = portfolio_stats(cand_w)
        if cand_s > best_sharpe_val:
            best_sharpe_val = cand_s
            best_sharpe_w = cand_w

    ms_ret, ms_vol, ms_sharpe = portfolio_stats(best_sharpe_w)
    max_sharpe_pt = PortfolioPoint(
        weights={t: float(w) for t, w in zip(tickers, best_sharpe_w)},
        expected_return=ms_ret,
        volatility=ms_vol,
        sharpe_ratio=ms_sharpe,
    )

    max_ret_res = minimize(
        fun=lambda w: -float(w @ mu_vec),
        x0=w_top,
        jac=lambda w: -mu_vec,
        method="SLSQP",
        bounds=bounds,
        constraints=[sum_constraint],
        options={"ftol": 1e-12, "maxiter": 500},
    )
    w_max_ret = _project_bounded_simplex(max_ret_res.x, min_weight, max_weight)
    max_feasible_ret = float(w_max_ret @ mu_vec)

    target_returns = np.linspace(gmv_ret, max_feasible_ret, max(frontier_points, 10))
    frontier_rows = []
    prev_w = w_gmv.copy()
    for target_r in target_returns:
        ret_constraint = {
            "type": "eq",
            "fun": lambda w, tr=target_r: float(w @ mu_vec) - tr,
            "jac": lambda w: mu_vec,
        }
        ef_res = minimize(
            fun=lambda w: 0.5 * float(w @ cov_ann @ w),
            x0=prev_w,
            jac=lambda w: cov_ann @ w,
            method="SLSQP",
            bounds=bounds,
            constraints=[sum_constraint, ret_constraint],
            options={"ftol": 1e-11, "maxiter": 500},
        )
        if not ef_res.success:
            continue
        w_ef = _project_bounded_simplex(ef_res.x, min_weight, max_weight)
        r_ef, v_ef, s_ef = portfolio_stats(w_ef)
        prev_w = w_ef
        frontier_rows.append({"return": r_ef, "volatility": v_ef, "sharpe": s_ef})

    efficient_frontier_df = pd.DataFrame(frontier_rows)

    w_sim = _sample_bounded_weights(
        n_assets, n_simulations, min_weight, max_weight, seed=seed
    )
    sim_rets = w_sim @ mu_vec
    sim_vols = np.sqrt(np.maximum(np.einsum("ij,jk,ik->i", w_sim, cov_ann, w_sim), 1e-16))
    sim_sharpes = (sim_rets - risk_free_rate) / sim_vols

    sim_data = {
        "return": sim_rets,
        "volatility": sim_vols,
        "sharpe": sim_sharpes,
    }
    for idx, ticker in enumerate(tickers):
        sim_data[f"w_{ticker}"] = w_sim[:, idx]
    simulations_df = pd.DataFrame(sim_data)

    return MarkowitzResult(
        tickers=tickers,
        expected_returns=pd.Series(mu_vec, index=tickers, name="annualized_return"),
        covariance_matrix=pd.DataFrame(cov_ann, index=tickers, columns=tickers),
        correlation_matrix=pd.DataFrame(corr_mat, index=tickers, columns=tickers),
        cov_method=cov_method,
        shrinkage_intensity=shrinkage,
        risk_free_rate=risk_free_rate,
        simulations=simulations_df,
        efficient_frontier=efficient_frontier_df,
        min_vol_portfolio=min_vol_pt,
        max_sharpe_portfolio=max_sharpe_pt,
    )
