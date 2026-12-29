"""
tools/calc/local_alpha_model.py
Zero-lookahead feature pipeline, regularized local alpha models, CPCV training,
immutable trial ledger logging, and Cold Path JSON artifact export (Stage 6).

Features (EXACTLY 7, strictly computed from t-1 observations; `atr_pct_14d` is
excluded from return prediction to prevent volatility-chasing beta and kept
strictly in `compute_lagged_exec_inputs` for `1 / atr_pct_14d` position sizing):
  1. xs_mom_20d            — Cross-sectional 20-day momentum z-score on t-1.
  2. xs_mom_60d            — Cross-sectional 60-day momentum z-score on t-1.
  3. xs_mom_120d           — Cross-sectional 120-day momentum z-score on t-1.
  4. vol_adj_ret_20d       — 20-day annualized return/vol ratio on t-1 (clipped [-10, 10]).
  5. rvol_20d              — 20-day relative volume (vol[t-1] / mean(vol[t-20..t-1])).
  6. dist_50dma            — Relative distance from 50-day SMA on t-1.
  7. macro_vix_term_regime — Lagged FRED VIX + 10Y-2Y regime composite:
                             tanh(T10Y2Y[t-1]) - tanh((VIX[t-1] - 20) / 10).

Models (pure NumPy, deterministic, zero pickle, zero external ML dependencies):
  - ZeroParamMomentumAlphaModel — Zero-parameter pure `xs_mom_60d` rank rule.
  - RidgeAlphaModel             — Analytical L2 linear regression with fold-internal standardization.
  - ElasticNetAlphaModel        — L1+L2 linear regression via deterministic coordinate descent.
  - ShallowTreeAlphaModel       — CART regression tree (max_depth<=3, min_child_samples>=100).
  - EnsembleAlphaModel          — Zero-grid-search 50/50 cross-sectionally standardized ensemble of
                                  `ZeroParamMomentumAlphaModel` + orthogonalized `RidgeAlphaModel`.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from tools.calc.cpcv import compute_pbo, generate_cpcv_splits
from tools.desk_config import DeskV2Config
from tools.tca_model import TCAModelV2

FEATURE_NAMES: Tuple[str, ...] = (
    "xs_mom_20d",
    "xs_mom_60d",
    "xs_mom_120d",
    "vol_adj_ret_20d",
    "rvol_20d",
    "dist_50dma",
    "macro_vix_term_regime",
)

XS_TECHNICAL_FEATURE_NAMES: Tuple[str, ...] = tuple(
    fname for fname in FEATURE_NAMES if fname != "macro_vix_term_regime"
)

ARTIFACT_SCHEMA_VERSION = "1.0.0"
DEFAULT_TRIALS_LOG_REL = Path("data") / "lake" / "experiment_trials.jsonl"
DEFAULT_ARTIFACT_REL = Path("config") / "local_alpha_weights.json"
DEFAULT_VOL_ADJ_CLIP = 10.0


def _normalize_dates(series_or_index: pd.Series | pd.Index) -> pd.DatetimeIndex:
    dt_idx = pd.DatetimeIndex(pd.to_datetime(series_or_index))
    if dt_idx.tz is not None:
        dt_idx = dt_idx.tz_convert(None)
    return dt_idx.normalize()


def _cross_sectional_zscore(wide_df: pd.DataFrame) -> pd.DataFrame:
    """Compute row-wise cross-sectional z-score using only active non-NaN symbols on each date."""
    mean_s = wide_df.mean(axis=1, skipna=True)
    std_s = wide_df.std(axis=1, ddof=1, skipna=True)
    centered = wide_df.sub(mean_s, axis=0)
    z = centered.div(std_s.where(std_s > 1e-8), axis=0)
    # Single-symbol or zero-variance rows have valid non-NaN values set to 0.0.
    zero_var = std_s.notna() & (std_s <= 1e-8)
    if bool(zero_var.any()):
        z.loc[zero_var] = centered.loc[zero_var].where(wide_df.loc[zero_var].isna(), 0.0)
    return z


def _pivot_etf_wide(etf_df: pd.DataFrame, *, end_date: Optional[pd.Timestamp] = None) -> Dict[str, pd.DataFrame]:
    required = {"date", "symbol", "open", "high", "low", "close", "volume"}
    missing = sorted(required - set(etf_df.columns))
    if missing:
        raise ValueError(f"etf_df missing required columns: {missing}")

    df = etf_df[["date", "symbol", "open", "high", "low", "close", "volume"]].copy()
    df["date"] = _normalize_dates(df["date"])
    df["symbol"] = df["symbol"].astype(str).str.upper()
    if end_date is not None:
        cutoff = pd.Timestamp(end_date).normalize()
        df = df[df["date"] <= cutoff].copy()
    if df.empty:
        raise ValueError("etf_df is empty after date filtering.")

    df = df.sort_values(["date", "symbol"]).drop_duplicates(subset=["date", "symbol"], keep="last")
    panels: Dict[str, pd.DataFrame] = {}
    for col in ("open", "high", "low", "close", "volume"):
        wide = df.pivot(index="date", columns="symbol", values=col).sort_index()
        wide = wide.reindex(sorted(wide.columns), axis=1)
        panels[col] = wide.astype(float)
    return panels


def compute_lagged_features(
    etf_df: pd.DataFrame,
    macro_df: Optional[pd.DataFrame] = None,
    *,
    end_date: Optional[str | pd.Timestamp] = None,
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """Compute the 7 strictly lagged (t-1) return-prediction features for every `(date, symbol)`.

    Structural zero-lookahead guarantee:
    All OHLCV and macro inputs are shifted by +1 bar BEFORE any rolling window or
    cross-sectional operation. Mutating bar `t` (or any bar `>= t`) leaves row `t`'s
    feature vector bit-for-bit identical. (`atr_pct_14d` is excluded from prediction
    features to prevent volatility-chasing beta and lives strictly in
    `compute_lagged_exec_inputs` for inverse-volatility position sizing.)
    """
    cutoff = pd.Timestamp(end_date).normalize() if end_date is not None else None
    wide = _pivot_etf_wide(etf_df, end_date=cutoff)
    dates = wide["close"].index
    symbols = list(wide["close"].columns)

    # Shift raw inputs strictly to t-1 BEFORE computing any indicator or cross-sectional stat.
    c_lag = wide["close"].shift(1)
    v_lag = wide["volume"].shift(1)

    # 1-3. Cross-sectional 20d / 60d / 120d momentum on t-1.
    xs_mom_20 = _cross_sectional_zscore(c_lag / c_lag.shift(20) - 1.0)
    xs_mom_60 = _cross_sectional_zscore(c_lag / c_lag.shift(60) - 1.0)
    xs_mom_120 = _cross_sectional_zscore(c_lag / c_lag.shift(120) - 1.0)

    # 4. 20d volatility-adjusted return on t-1 (clipped to prevent tiny-vol bond blowups).
    daily_ret_lag = c_lag.pct_change(fill_method=None)
    ret_mean_20 = daily_ret_lag.rolling(20, min_periods=20).mean()
    ret_std_20 = daily_ret_lag.rolling(20, min_periods=20).std(ddof=1).clip(lower=1e-6)
    vol_adj_ret_20 = (ret_mean_20 / ret_std_20 * math.sqrt(252.0)).clip(
        lower=-DEFAULT_VOL_ADJ_CLIP,
        upper=DEFAULT_VOL_ADJ_CLIP,
    )

    # 5. 20d Relative Volume strictly on t-1.
    vol_mean_20 = v_lag.rolling(20, min_periods=20).mean()
    rvol_20 = (v_lag / vol_mean_20.where(vol_mean_20 > 0.0)).clip(lower=0.0, upper=20.0)

    # 6. Distance from 50-DMA strictly on t-1.
    sma_50_lag = c_lag.rolling(50, min_periods=50).mean()
    dist_50dma = c_lag / sma_50_lag.clip(lower=1e-6) - 1.0

    # 8. FRED VIX + 10Y-2Y macro regime strictly lagged to t-1 (backward-only ffill, zero bfill).
    t10y2y_available = False
    vix_available = False
    if macro_df is not None and not macro_df.empty:
        m = macro_df.copy()
        if "date" in m.columns:
            m["date"] = _normalize_dates(m["date"])
            m = m.set_index("date")
        elif isinstance(m.index, pd.DatetimeIndex):
            m.index = _normalize_dates(m.index)
        else:
            raise ValueError("macro_df must have a 'date' column or DatetimeIndex.")
        if cutoff is not None:
            m = m[m.index <= cutoff].copy()
        m = m.sort_index()
        m = m[~m.index.duplicated(keep="last")]
        # Reindex on the union so observations on market-closed dates can still ffill into t-1.
        union_idx = m.index.union(dates).sort_values()
        m_aligned = m.reindex(union_idx).ffill().reindex(dates)
        if "VIXCLS" in m_aligned.columns and m_aligned["VIXCLS"].notna().any():
            vix_available = True
            vix_lag = pd.to_numeric(m_aligned["VIXCLS"], errors="coerce").shift(1)
        else:
            vix_lag = pd.Series(20.0, index=dates, dtype=float)
        if "T10Y2Y" in m_aligned.columns and m_aligned["T10Y2Y"].notna().any():
            t10y2y_available = True
            t10y2y_lag = pd.to_numeric(m_aligned["T10Y2Y"], errors="coerce").shift(1).fillna(0.0)
        else:
            t10y2y_lag = pd.Series(0.0, index=dates, dtype=float)
    else:
        vix_lag = pd.Series(20.0, index=dates, dtype=float)
        t10y2y_lag = pd.Series(0.0, index=dates, dtype=float)

    macro_regime_s = np.tanh(t10y2y_lag) - np.tanh((vix_lag - 20.0) / 10.0)
    # Broadcast identical date-level macro regime value across symbols without modifying dtype.
    macro_regime_wide = pd.DataFrame(
        np.repeat(macro_regime_s.to_numpy(dtype=float)[:, None], len(symbols), axis=1),
        index=dates,
        columns=symbols,
    )

    feature_frames: Dict[str, pd.DataFrame] = {
        "xs_mom_20d": xs_mom_20,
        "xs_mom_60d": xs_mom_60,
        "xs_mom_120d": xs_mom_120,
        "vol_adj_ret_20d": vol_adj_ret_20,
        "rvol_20d": rvol_20,
        "dist_50dma": dist_50dma,
        "macro_vix_term_regime": macro_regime_wide,
    }

    # Preserve exact long panel ordering sorted by (date, symbol) with zero mutation of float64 bits.
    parts: List[pd.Series] = []
    for fname in FEATURE_NAMES:
        stacked = feature_frames[fname].stack(future_stack=True).rename(fname)
        parts.append(stacked)
    panel = pd.concat(parts, axis=1)
    panel.index.names = ["date", "symbol"]
    panel = panel.reset_index().sort_values(["date", "symbol"]).reset_index(drop=True)

    meta: Dict[str, Any] = {
        "feature_names": list(FEATURE_NAMES),
        "n_dates": int(len(dates)),
        "n_symbols": int(len(symbols)),
        "date_min": str(dates.min())[:10],
        "date_max": str(dates.max())[:10],
        "vix_available": bool(vix_available),
        "macro_t10y2y_available": bool(t10y2y_available),
    }
    return panel, meta


def compute_forward_excess_returns(
    etf_df: pd.DataFrame,
    *,
    horizon_days: int = 20,
    ff_factors_df: Optional[pd.DataFrame] = None,
    end_date: Optional[str | pd.Timestamp] = None,
) -> pd.DataFrame:
    """Compute forward `horizon_days` Open-to-Open excess return labels (separate from features).

    Row `(date = t, symbol = s)` receives `open[t + H] / open[t] - 1.0 - rf_fwd[t, t+H)`.
    """
    if horizon_days < 1:
        raise ValueError(f"horizon_days must be >= 1, got {horizon_days}.")

    cutoff = pd.Timestamp(end_date).normalize() if end_date is not None else None
    wide_open = _pivot_etf_wide(etf_df, end_date=cutoff)["open"]
    dates = wide_open.index
    fwd_raw = wide_open.shift(-horizon_days) / wide_open.clip(lower=1e-6) - 1.0

    if ff_factors_df is not None and not ff_factors_df.empty and "RF" in ff_factors_df.columns:
        ff = ff_factors_df.copy()
        if "date" in ff.columns:
            ff["date"] = _normalize_dates(ff["date"])
            ff = ff.set_index("date")
        elif isinstance(ff.index, pd.DatetimeIndex):
            ff.index = _normalize_dates(ff.index)
        if cutoff is not None:
            ff = ff[ff.index <= cutoff].copy()
        rf_daily = pd.to_numeric(ff["RF"], errors="coerce").reindex(dates).ffill().fillna(0.0)
        # Forward cumulative RF over [t, t + horizon_days) aligned to the holding interval.
        log_rf = np.log1p(rf_daily.clip(lower=-0.5))
        rf_arr = log_rf.to_numpy(dtype=float)
        rf_fwd = np.full(len(dates), np.nan, dtype=float)
        csum = np.concatenate([[0.0], np.cumsum(rf_arr)])
        if len(dates) > horizon_days:
            rf_fwd[: len(dates) - horizon_days] = np.expm1(
                csum[horizon_days : len(dates)] - csum[: len(dates) - horizon_days]
            )
        fwd_excess = fwd_raw.sub(pd.Series(rf_fwd, index=dates), axis=0)
    else:
        fwd_excess = fwd_raw

    out = fwd_excess.stack(future_stack=True).rename("target_fwd_ret").reset_index()
    out.columns = ["date", "symbol", "target_fwd_ret"]
    return out.sort_values(["date", "symbol"]).reset_index(drop=True)


def build_training_panel(
    etf_df: pd.DataFrame,
    macro_df: Optional[pd.DataFrame] = None,
    ff_factors_df: Optional[pd.DataFrame] = None,
    *,
    horizon_days: int = 20,
    end_date: Optional[str | pd.Timestamp] = None,
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """Join strictly lagged 7-feature matrix with forward `horizon_days` excess returns."""
    feat_df, meta = compute_lagged_features(etf_df, macro_df, end_date=end_date)
    tgt_df = compute_forward_excess_returns(
        etf_df,
        horizon_days=horizon_days,
        ff_factors_df=ff_factors_df,
        end_date=end_date,
    )
    merged = pd.merge(feat_df, tgt_df, on=["date", "symbol"], how="left")
    merged = merged.dropna(subset=list(FEATURE_NAMES) + ["target_fwd_ret"]).reset_index(drop=True)
    meta["horizon_days"] = int(horizon_days)
    meta["n_usable_rows"] = int(len(merged))
    meta["n_usable_dates"] = int(merged["date"].nunique()) if not merged.empty else 0
    return merged, meta


def _standardize_fit(x: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    mean = np.mean(x, axis=0)
    std = np.std(x, axis=0, ddof=0)
    std_safe = np.where(std > 1e-12, std, 1.0)
    return (x - mean) / std_safe, mean, std_safe


def _standardize_apply(x: np.ndarray, mean: np.ndarray, std: np.ndarray) -> np.ndarray:
    return (x - mean) / std


def _soft_threshold(val: float, thresh: float) -> float:
    if val > thresh:
        return val - thresh
    if val < -thresh:
        return val + thresh
    return 0.0


class RidgeAlphaModel:
    """Closed-form L2-regularized linear regression with fold-internal standardization."""

    model_type = "ridge"

    def __init__(self, alpha: float = 100.0) -> None:
        if alpha < 0.0 or not math.isfinite(alpha):
            raise ValueError(f"alpha must be finite and >= 0, got {alpha}.")
        self.alpha = float(alpha)
        self.mean_: Optional[np.ndarray] = None
        self.std_: Optional[np.ndarray] = None
        self.coef_: Optional[np.ndarray] = None
        self.intercept_: float = 0.0

    def fit(self, x: np.ndarray, y: np.ndarray) -> "RidgeAlphaModel":
        x_arr = np.asarray(x, dtype=float)
        y_arr = np.asarray(y, dtype=float).reshape(-1)
        x_std, mean, std = _standardize_fit(x_arr)
        y_mean = float(np.mean(y_arr))
        y_c = y_arr - y_mean
        n_feat = x_std.shape[1]
        gram = x_std.T @ x_std + self.alpha * np.eye(n_feat, dtype=float)
        rhs = x_std.T @ y_c
        coef = np.linalg.solve(gram, rhs)
        self.mean_ = mean
        self.std_ = std
        self.coef_ = coef
        self.intercept_ = y_mean
        return self

    def predict(self, x: np.ndarray) -> np.ndarray:
        if self.coef_ is None or self.mean_ is None or self.std_ is None:
            raise RuntimeError("RidgeAlphaModel must be fitted before predict().")
        x_std = _standardize_apply(np.asarray(x, dtype=float), self.mean_, self.std_)
        return x_std @ self.coef_ + self.intercept_

    def get_hyperparams(self) -> Dict[str, Any]:
        return {"alpha": self.alpha}

    def export_state(self) -> Dict[str, Any]:
        if self.coef_ is None or self.mean_ is None or self.std_ is None:
            raise RuntimeError("Cannot export unfitted RidgeAlphaModel.")
        return {
            "scaler": {"mean": [float(v) for v in self.mean_], "std": [float(v) for v in self.std_]},
            "parameters": {"coef": [float(v) for v in self.coef_], "intercept": float(self.intercept_)},
        }

    @classmethod
    def from_state(cls, hyperparams: Dict[str, Any], state: Dict[str, Any]) -> "RidgeAlphaModel":
        model = cls(alpha=float(hyperparams["alpha"]))
        model.mean_ = np.asarray(state["scaler"]["mean"], dtype=float)
        model.std_ = np.asarray(state["scaler"]["std"], dtype=float)
        model.coef_ = np.asarray(state["parameters"]["coef"], dtype=float)
        model.intercept_ = float(state["parameters"]["intercept"])
        return model


class ElasticNetAlphaModel:
    """Deterministic coordinate-descent ElasticNet with fold-internal standardization."""

    model_type = "elastic_net"

    def __init__(
        self,
        alpha: float = 0.001,
        l1_ratio: float = 0.5,
        max_iter: int = 500,
        tol: float = 1e-7,
    ) -> None:
        if alpha < 0.0 or not math.isfinite(alpha):
            raise ValueError(f"alpha must be finite and >= 0, got {alpha}.")
        if not (0.0 <= l1_ratio <= 1.0):
            raise ValueError(f"l1_ratio must be in [0, 1], got {l1_ratio}.")
        self.alpha = float(alpha)
        self.l1_ratio = float(l1_ratio)
        self.max_iter = int(max_iter)
        self.tol = float(tol)
        self.mean_: Optional[np.ndarray] = None
        self.std_: Optional[np.ndarray] = None
        self.coef_: Optional[np.ndarray] = None
        self.intercept_: float = 0.0

    def fit(self, x: np.ndarray, y: np.ndarray) -> "ElasticNetAlphaModel":
        x_arr = np.asarray(x, dtype=float)
        y_arr = np.asarray(y, dtype=float).reshape(-1)
        n_samples, n_feat = x_arr.shape
        x_std, mean, std = _standardize_fit(x_arr)
        y_mean = float(np.mean(y_arr))
        y_c = y_arr - y_mean

        # scikit-learn objective: (1 / (2n)) ||y - Xw||^2 + alpha*l1*|w|_1 + 0.5*alpha*(1-l1)*||w||^2
        l1_pen = self.alpha * self.l1_ratio
        l2_pen = self.alpha * (1.0 - self.l1_ratio)
        col_norm = np.sum(x_std * x_std, axis=0) / float(n_samples)
        w = np.zeros(n_feat, dtype=float)
        residual = y_c.copy()

        for _ in range(self.max_iter):
            max_delta = 0.0
            for j in range(n_feat):
                denom = float(col_norm[j]) + l2_pen
                if denom <= 1e-12:
                    continue
                old_wj = float(w[j])
                xj = x_std[:, j]
                rho = float(np.dot(xj, residual)) / float(n_samples) + float(col_norm[j]) * old_wj
                new_wj = _soft_threshold(rho, l1_pen) / denom
                if new_wj != old_wj:
                    residual -= (new_wj - old_wj) * xj
                    w[j] = new_wj
                    delta = abs(new_wj - old_wj)
                    if delta > max_delta:
                        max_delta = delta
            if max_delta < self.tol:
                break

        self.mean_ = mean
        self.std_ = std
        self.coef_ = w
        self.intercept_ = y_mean
        return self

    def predict(self, x: np.ndarray) -> np.ndarray:
        if self.coef_ is None or self.mean_ is None or self.std_ is None:
            raise RuntimeError("ElasticNetAlphaModel must be fitted before predict().")
        x_std = _standardize_apply(np.asarray(x, dtype=float), self.mean_, self.std_)
        return x_std @ self.coef_ + self.intercept_

    def get_hyperparams(self) -> Dict[str, Any]:
        return {
            "alpha": self.alpha,
            "l1_ratio": self.l1_ratio,
            "max_iter": self.max_iter,
            "tol": self.tol,
        }

    def export_state(self) -> Dict[str, Any]:
        if self.coef_ is None or self.mean_ is None or self.std_ is None:
            raise RuntimeError("Cannot export unfitted ElasticNetAlphaModel.")
        return {
            "scaler": {"mean": [float(v) for v in self.mean_], "std": [float(v) for v in self.std_]},
            "parameters": {"coef": [float(v) for v in self.coef_], "intercept": float(self.intercept_)},
        }

    @classmethod
    def from_state(cls, hyperparams: Dict[str, Any], state: Dict[str, Any]) -> "ElasticNetAlphaModel":
        model = cls(
            alpha=float(hyperparams["alpha"]),
            l1_ratio=float(hyperparams["l1_ratio"]),
            max_iter=int(hyperparams.get("max_iter", 500)),
            tol=float(hyperparams.get("tol", 1e-7)),
        )
        model.mean_ = np.asarray(state["scaler"]["mean"], dtype=float)
        model.std_ = np.asarray(state["scaler"]["std"], dtype=float)
        model.coef_ = np.asarray(state["parameters"]["coef"], dtype=float)
        model.intercept_ = float(state["parameters"]["intercept"])
        return model


class ShallowTreeAlphaModel:
    """Deterministic pure-NumPy CART regression tree regularized by max_depth & min_child_samples."""

    model_type = "shallow_tree"

    def __init__(self, max_depth: int = 3, min_child_samples: int = 100, n_thresholds: int = 24) -> None:
        if max_depth < 1 or max_depth > 6:
            raise ValueError(f"max_depth must be in [1, 6], got {max_depth}.")
        if min_child_samples < 1:
            raise ValueError(f"min_child_samples must be >= 1, got {min_child_samples}.")
        self.max_depth = int(max_depth)
        self.min_child_samples = int(min_child_samples)
        self.n_thresholds = int(max(4, n_thresholds))
        self.tree_: Optional[Dict[str, Any]] = None

    def _build_node(self, x: np.ndarray, y: np.ndarray, depth: int) -> Dict[str, Any]:
        n_samples = int(y.size)
        node_val = float(np.mean(y))
        if depth >= self.max_depth or n_samples < 2 * self.min_child_samples:
            return {"leaf": True, "value": node_val, "n": n_samples}

        total_sum = float(np.sum(y))
        total_sq = float(np.sum(y * y))
        parent_sse = max(0.0, total_sq - (total_sum * total_sum) / float(n_samples))
        best_sse = parent_sse
        best_feat = -1
        best_thresh = 0.0

        quantiles = np.linspace(0.05, 0.95, self.n_thresholds)
        for j in range(x.shape[1]):
            col = x[:, j]
            cands = np.unique(np.quantile(col, quantiles))
            if cands.size == 0:
                continue
            for thresh in cands:
                left_mask = col <= thresh
                n_left = int(np.sum(left_mask))
                n_right = n_samples - n_left
                if n_left < self.min_child_samples or n_right < self.min_child_samples:
                    continue
                sum_l = float(np.sum(y[left_mask]))
                sum_r = total_sum - sum_l
                sse = max(0.0, total_sq - (sum_l * sum_l) / float(n_left) - (sum_r * sum_r) / float(n_right))
                if sse < best_sse - 1e-12:
                    best_sse = sse
                    best_feat = j
                    best_thresh = float(thresh)

        if best_feat < 0:
            return {"leaf": True, "value": node_val, "n": n_samples}

        left_mask = x[:, best_feat] <= best_thresh
        return {
            "leaf": False,
            "feature_idx": best_feat,
            "threshold": best_thresh,
            "value": node_val,
            "n": n_samples,
            "left": self._build_node(x[left_mask], y[left_mask], depth + 1),
            "right": self._build_node(x[~left_mask], y[~left_mask], depth + 1),
        }

    def fit(self, x: np.ndarray, y: np.ndarray) -> "ShallowTreeAlphaModel":
        x_arr = np.asarray(x, dtype=float)
        y_arr = np.asarray(y, dtype=float).reshape(-1)
        self.tree_ = self._build_node(x_arr, y_arr, depth=0)
        return self

    def _predict_into(self, node: Dict[str, Any], x: np.ndarray, mask: np.ndarray, out: np.ndarray) -> None:
        if not bool(np.any(mask)):
            return
        if node.get("leaf", True):
            out[mask] = float(node["value"])
            return
        feat = int(node["feature_idx"])
        thresh = float(node["threshold"])
        go_left = mask & (x[:, feat] <= thresh)
        go_right = mask & (~go_left)
        self._predict_into(node["left"], x, go_left, out)
        self._predict_into(node["right"], x, go_right, out)

    def predict(self, x: np.ndarray) -> np.ndarray:
        if self.tree_ is None:
            raise RuntimeError("ShallowTreeAlphaModel must be fitted before predict().")
        x_arr = np.asarray(x, dtype=float)
        out = np.empty(x_arr.shape[0], dtype=float)
        self._predict_into(self.tree_, x_arr, np.ones(x_arr.shape[0], dtype=bool), out)
        return out

    def get_hyperparams(self) -> Dict[str, Any]:
        return {
            "max_depth": self.max_depth,
            "min_child_samples": self.min_child_samples,
            "n_thresholds": self.n_thresholds,
        }

    def export_state(self) -> Dict[str, Any]:
        if self.tree_ is None:
            raise RuntimeError("Cannot export unfitted ShallowTreeAlphaModel.")
        return {"scaler": None, "parameters": {"tree": self.tree_}}

    @classmethod
    def from_state(cls, hyperparams: Dict[str, Any], state: Dict[str, Any]) -> "ShallowTreeAlphaModel":
        model = cls(
            max_depth=int(hyperparams["max_depth"]),
            min_child_samples=int(hyperparams["min_child_samples"]),
            n_thresholds=int(hyperparams.get("n_thresholds", 24)),
        )
        model.tree_ = state["parameters"]["tree"]
        return model


class ZeroParamMomentumAlphaModel:
    """Zero-free-parameter cross-sectional momentum rank model (pure xs_mom_60d)."""

    model_type = "xs_momentum_rule"

    def __init__(self, feature_name: str = "xs_mom_60d", feature_idx: Optional[int] = None) -> None:
        self.feature_name = str(feature_name)
        if feature_idx is None:
            if self.feature_name in FEATURE_NAMES:
                self.feature_idx = FEATURE_NAMES.index(self.feature_name)
            else:
                raise ValueError(f"Unknown feature_name {self.feature_name!r} and no feature_idx provided.")
        else:
            self.feature_idx = int(feature_idx)
        self.fitted_: bool = False

    def fit(self, x: np.ndarray, y: np.ndarray) -> "ZeroParamMomentumAlphaModel":
        x_arr = np.asarray(x, dtype=float)
        if x_arr.ndim != 2 or self.feature_idx < 0 or self.feature_idx >= x_arr.shape[1]:
            raise ValueError(
                f"ZeroParamMomentumAlphaModel feature_idx={self.feature_idx} out of range for shape {x_arr.shape}."
            )
        self.fitted_ = True
        return self

    def predict(self, x: np.ndarray) -> np.ndarray:
        x_arr = np.asarray(x, dtype=float)
        return np.asarray(x_arr[:, self.feature_idx], dtype=float).copy()

    def get_hyperparams(self) -> Dict[str, Any]:
        return {"feature_name": self.feature_name, "feature_idx": self.feature_idx}

    def export_state(self) -> Dict[str, Any]:
        return {
            "scaler": None,
            "parameters": {"feature_name": self.feature_name, "feature_idx": self.feature_idx},
        }

    @classmethod
    def from_state(cls, hyperparams: Dict[str, Any], state: Dict[str, Any]) -> "ZeroParamMomentumAlphaModel":
        params = state.get("parameters", {})
        fname = str(params.get("feature_name", hyperparams.get("feature_name", "xs_mom_60d")))
        default_idx = FEATURE_NAMES.index(fname) if fname in FEATURE_NAMES else 0
        fidx = int(params.get("feature_idx", hyperparams.get("feature_idx", default_idx)))
        return cls(feature_name=fname, feature_idx=fidx)


def _xs_zscore_vector(vals: np.ndarray) -> np.ndarray:
    """Cross-sectionally z-score a 1D score vector across active finite entries."""
    arr = np.asarray(vals, dtype=float).reshape(-1)
    out = np.zeros_like(arr, dtype=float)
    finite = np.isfinite(arr)
    n_fin = int(np.sum(finite))
    if n_fin < 2:
        return out
    sub = arr[finite]
    mean = float(np.mean(sub))
    std = float(np.std(sub, ddof=1))
    if not math.isfinite(std) or std <= 1e-8:
        return out
    out[finite] = (sub - mean) / std
    return out


def _xs_zscore_by_date(vals: np.ndarray, dates: Optional[np.ndarray] = None) -> np.ndarray:
    """Cross-sectionally z-score predictions per date (or across the whole slice if single-date)."""
    arr = np.asarray(vals, dtype=float).reshape(-1)
    if dates is None:
        return _xs_zscore_vector(arr)
    d_arr = np.asarray(dates).reshape(-1)
    if d_arr.shape[0] != arr.shape[0]:
        raise ValueError(f"dates length ({d_arr.shape[0]}) does not match predictions ({arr.shape[0]}).")
    out = np.zeros_like(arr, dtype=float)
    order = np.argsort(d_arr, kind="mergesort")
    d_sorted = d_arr[order]
    boundaries = np.flatnonzero(d_sorted[1:] != d_sorted[:-1]) + 1
    starts = np.concatenate([[0], boundaries])
    ends = np.concatenate([boundaries, [d_sorted.size]])
    for lo, hi in zip(starts, ends):
        idx = order[int(lo):int(hi)]
        out[idx] = _xs_zscore_vector(arr[idx])
    return out


class EnsembleAlphaModel:
    """Zero-grid-search 50/50 fixed-weight ensemble of xs_momentum_rule and orthogonalized Ridge.

    Combines:
      1. `momentum_weight` * cross-sectionally z-scored `ZeroParamMomentumAlphaModel` (`xs_mom_60d`)
      2. `ridge_weight` * cross-sectionally z-scored orthogonalized `RidgeAlphaModel(alpha=ridge_alpha)`
         where `atr_pct_14d` / volatility columns are excluded from the linear fit so it cannot
         load on raw volatility risk premia.
    """

    model_type = "ensemble"

    def __init__(
        self,
        *,
        momentum_weight: float = 0.5,
        ridge_weight: float = 0.5,
        momentum_feature: str = "xs_mom_60d",
        ridge_alpha: float = 500.0,
        feature_names: Sequence[str] = FEATURE_NAMES,
        exclude_vol_features: Sequence[str] = ("atr_pct_14d",),
        exclude_ridge_features: Sequence[str] = (),
        exclude_macro_regime: bool = False,
    ) -> None:
        w_m = float(momentum_weight)
        w_r = float(ridge_weight)
        if not (math.isfinite(w_m) and math.isfinite(w_r)) or w_m < 0.0 or w_r < 0.0 or (w_m + w_r) <= 0.0:
            raise ValueError(f"Ensemble weights must be finite, >= 0, and sum > 0; got ({w_m}, {w_r}).")
        self.momentum_weight = w_m
        self.ridge_weight = w_r
        self.momentum_feature = str(momentum_feature)
        self.ridge_alpha = float(ridge_alpha)
        self.feature_names = tuple(str(f) for f in feature_names)
        self.exclude_vol_features = tuple(str(f) for f in exclude_vol_features)
        self.exclude_ridge_features = tuple(str(f) for f in exclude_ridge_features)
        self.exclude_macro_regime = bool(exclude_macro_regime)

        if self.momentum_feature in self.feature_names:
            mom_idx: Optional[int] = self.feature_names.index(self.momentum_feature)
        else:
            mom_idx = None
        self._explicit_mom_idx = mom_idx
        self.momentum_model = ZeroParamMomentumAlphaModel(
            feature_name=self.momentum_feature,
            feature_idx=mom_idx if mom_idx is not None else 0,
        )
        self.ridge_model = RidgeAlphaModel(alpha=self.ridge_alpha)
        self.ridge_col_indices_: Optional[List[int]] = None

    def _resolve_columns(self, n_cols: int) -> Tuple[int, List[int]]:
        if n_cols == len(self.feature_names):
            mom_idx = (
                self.feature_names.index(self.momentum_feature)
                if self.momentum_feature in self.feature_names
                else min(1, n_cols - 1)
            )
            excluded = set(self.exclude_vol_features) | set(self.exclude_ridge_features)
            if self.exclude_macro_regime:
                excluded.add("macro_vix_term_regime")
            ridge_cols = [
                i for i, fname in enumerate(self.feature_names)
                if fname not in excluded and "atr_pct" not in fname.lower()
            ]
            if not ridge_cols:
                ridge_cols = list(range(n_cols))
            return mom_idx, ridge_cols
        # Generic fallback when called in unit tests with arbitrary feature width.
        mom_idx = min(1, n_cols - 1) if self.momentum_feature == "xs_mom_60d" else 0
        return mom_idx, list(range(n_cols))

    def fit(self, x: np.ndarray, y: np.ndarray) -> "EnsembleAlphaModel":
        x_arr = np.asarray(x, dtype=float)
        y_arr = np.asarray(y, dtype=float).reshape(-1)
        if x_arr.ndim != 2 or x_arr.shape[1] < 1:
            raise ValueError(f"EnsembleAlphaModel expects 2D array with >= 1 feature, got {x_arr.shape}.")
        mom_idx, ridge_cols = self._resolve_columns(x_arr.shape[1])
        self.momentum_model = ZeroParamMomentumAlphaModel(
            feature_name=self.momentum_feature,
            feature_idx=mom_idx,
        )
        self.momentum_model.fit(x_arr, y_arr)
        self.ridge_col_indices_ = ridge_cols
        self.ridge_model.fit(x_arr[:, ridge_cols], y_arr)
        return self

    def predict(self, x: np.ndarray, *, dates: Optional[np.ndarray] = None) -> np.ndarray:
        if self.ridge_col_indices_ is None or self.ridge_model.coef_ is None:
            raise RuntimeError("EnsembleAlphaModel must be fitted before predict().")
        x_arr = np.asarray(x, dtype=float)
        s_mom = self.momentum_model.predict(x_arr)
        s_ridge = self.ridge_model.predict(x_arr[:, self.ridge_col_indices_])
        z_mom = _xs_zscore_by_date(s_mom, dates=dates)
        z_ridge = _xs_zscore_by_date(s_ridge, dates=dates)
        return self.momentum_weight * z_mom + self.ridge_weight * z_ridge

    def get_hyperparams(self) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "momentum_weight": self.momentum_weight,
            "ridge_weight": self.ridge_weight,
            "momentum_feature": self.momentum_feature,
            "ridge_alpha": self.ridge_alpha,
        }
        if self.exclude_macro_regime:
            params["exclude_macro_regime"] = True
        if self.exclude_ridge_features:
            params["exclude_ridge_features"] = list(self.exclude_ridge_features)
        return params

    def export_state(self) -> Dict[str, Any]:
        if self.ridge_col_indices_ is None or self.ridge_model.coef_ is None:
            raise RuntimeError("Cannot export unfitted EnsembleAlphaModel.")
        ridge_state = self.ridge_model.export_state()
        mom_state = self.momentum_model.export_state()
        return {
            "scaler": ridge_state["scaler"],
            "parameters": {
                "momentum": mom_state["parameters"],
                "ridge": ridge_state["parameters"],
                "ridge_col_indices": [int(i) for i in self.ridge_col_indices_],
                "feature_names": list(self.feature_names),
                "exclude_vol_features": list(self.exclude_vol_features),
                "exclude_ridge_features": list(self.exclude_ridge_features),
                "exclude_macro_regime": bool(self.exclude_macro_regime),
            },
        }

    @classmethod
    def from_state(cls, hyperparams: Dict[str, Any], state: Dict[str, Any]) -> "EnsembleAlphaModel":
        params = state["parameters"]
        model = cls(
            momentum_weight=float(hyperparams.get("momentum_weight", 0.5)),
            ridge_weight=float(hyperparams.get("ridge_weight", 0.5)),
            momentum_feature=str(hyperparams.get("momentum_feature", "xs_mom_60d")),
            ridge_alpha=float(hyperparams.get("ridge_alpha", 500.0)),
            feature_names=tuple(params.get("feature_names", FEATURE_NAMES)),
            exclude_vol_features=tuple(params.get("exclude_vol_features", ("atr_pct_14d",))),
            exclude_ridge_features=tuple(
                params.get("exclude_ridge_features", hyperparams.get("exclude_ridge_features", ()))
            ),
            exclude_macro_regime=bool(
                params.get("exclude_macro_regime", hyperparams.get("exclude_macro_regime", False))
            ),
        )
        mom_params = params["momentum"]
        model.momentum_model = ZeroParamMomentumAlphaModel.from_state(
            mom_params,
            {"scaler": None, "parameters": mom_params},
        )
        model.momentum_model.fitted_ = True
        model.ridge_model = RidgeAlphaModel.from_state(
            {"alpha": model.ridge_alpha},
            {"scaler": state["scaler"], "parameters": params["ridge"]},
        )
        model.ridge_col_indices_ = [int(i) for i in params["ridge_col_indices"]]
        return model


AlphaModel = (
    ZeroParamMomentumAlphaModel
    | RidgeAlphaModel
    | ElasticNetAlphaModel
    | ShallowTreeAlphaModel
    | EnsembleAlphaModel
)


def build_model(
    model_type: str,
    hyperparams: Dict[str, Any],
    *,
    feature_names: Sequence[str] = FEATURE_NAMES,
) -> AlphaModel:
    kind = str(model_type).strip().lower()
    if kind == "xs_momentum_rule":
        fname = str(hyperparams.get("feature_name", "xs_mom_60d"))
        fidx = hyperparams.get("feature_idx")
        if fidx is None:
            feat_list = list(feature_names)
            if fname not in feat_list:
                raise ValueError(f"Feature {fname!r} not found in feature_names {feat_list}.")
            fidx = feat_list.index(fname)
        return ZeroParamMomentumAlphaModel(feature_name=fname, feature_idx=int(fidx))
    if kind == "ridge":
        return RidgeAlphaModel(alpha=float(hyperparams.get("alpha", 100.0)))
    if kind == "elastic_net":
        return ElasticNetAlphaModel(
            alpha=float(hyperparams.get("alpha", 0.001)),
            l1_ratio=float(hyperparams.get("l1_ratio", 0.5)),
            max_iter=int(hyperparams.get("max_iter", 500)),
            tol=float(hyperparams.get("tol", 1e-7)),
        )
    if kind == "shallow_tree":
        return ShallowTreeAlphaModel(
            max_depth=int(hyperparams.get("max_depth", 3)),
            min_child_samples=int(hyperparams.get("min_child_samples", 100)),
            n_thresholds=int(hyperparams.get("n_thresholds", 24)),
        )
    if kind == "ensemble":
        return EnsembleAlphaModel(
            momentum_weight=float(hyperparams.get("momentum_weight", 0.5)),
            ridge_weight=float(hyperparams.get("ridge_weight", 0.5)),
            momentum_feature=str(hyperparams.get("momentum_feature", "xs_mom_60d")),
            ridge_alpha=float(hyperparams.get("ridge_alpha", 500.0)),
            feature_names=feature_names,
            exclude_vol_features=tuple(hyperparams.get("exclude_vol_features", ("atr_pct_14d",))),
            exclude_ridge_features=tuple(hyperparams.get("exclude_ridge_features", ())),
            exclude_macro_regime=bool(hyperparams.get("exclude_macro_regime", False)),
        )
    raise ValueError(f"Unsupported model_type: {model_type}")


@dataclass(frozen=True)
class ModelCandidate:
    model_type: str
    hyperparams: Dict[str, Any]


def default_model_candidates() -> List[ModelCandidate]:
    """Minimal, pre-specified, non-collinear candidate set (3 candidates total).

    Eliminates the near-collinear 4-Ridge grid and removes `atr_pct_14d` from X
    so linear models cannot chase high-volatility beta:
      1. Zero-parameter pure `xs_mom_60d` rank rule + `dist_50dma > 0` + `1/atr_pct_14d`.
      2. Orthogonalized `RidgeAlphaModel(alpha=500.0)` (no `atr_pct_14d` in X).
      3. Orthogonalized `ElasticNetAlphaModel(alpha=0.01, l1_ratio=0.5)` (no `atr_pct_14d` in X).
    """
    return [
        ModelCandidate("xs_momentum_rule", {"feature_name": "xs_mom_60d"}),
        ModelCandidate("ridge", {"alpha": 500.0}),
        ModelCandidate("elastic_net", {"alpha": 0.01, "l1_ratio": 0.5}),
    ]


def compute_lagged_rf_daily(
    dates: pd.DatetimeIndex | Sequence[Any],
    macro_df: Optional[pd.DataFrame] = None,
    ff_factors_df: Optional[pd.DataFrame] = None,
    *,
    end_date: Optional[str | pd.Timestamp] = None,
) -> np.ndarray:
    """Compute strictly t-1 lagged daily risk-free / T-bill return aligned to `dates`.

    Uses `DGS3MO / 100.0 / 252.0` from `macro_df` (backward-only ffill, clipped >= 0.0,
    strictly shifted by +1 bar), falling back to `ff_factors_df["RF"]` (backward-only
    ffill, clipped >= 0.0, strictly shifted by +1 bar), and finally 0.0.
    """
    dt_idx = _normalize_dates(pd.DatetimeIndex(dates))
    cutoff = pd.Timestamp(end_date).normalize() if end_date is not None else None

    dgs_lag = pd.Series(np.nan, index=dt_idx, dtype=float)
    if macro_df is not None and not macro_df.empty and "DGS3MO" in macro_df.columns:
        m = macro_df.copy()
        if "date" in m.columns:
            m["date"] = _normalize_dates(m["date"])
            m = m.set_index("date")
        elif isinstance(m.index, pd.DatetimeIndex):
            m.index = _normalize_dates(m.index)
        else:
            raise ValueError("macro_df must have a 'date' column or DatetimeIndex.")
        if cutoff is not None:
            m = m[m.index <= cutoff].copy()
        m = m.sort_index()
        m = m[~m.index.duplicated(keep="last")]
        union_idx = m.index.union(dt_idx).sort_values()
        dgs_aligned = pd.to_numeric(m["DGS3MO"], errors="coerce").reindex(union_idx).ffill().reindex(dt_idx)
        dgs_lag = (dgs_aligned / 100.0 / 252.0).clip(lower=0.0).shift(1)

    ff_lag = pd.Series(np.nan, index=dt_idx, dtype=float)
    if ff_factors_df is not None and not ff_factors_df.empty and "RF" in ff_factors_df.columns:
        ff = ff_factors_df.copy()
        if "date" in ff.columns:
            ff["date"] = _normalize_dates(ff["date"])
            ff = ff.set_index("date")
        elif isinstance(ff.index, pd.DatetimeIndex):
            ff.index = _normalize_dates(ff.index)
        else:
            raise ValueError("ff_factors_df must have a 'date' column or DatetimeIndex.")
        if cutoff is not None:
            ff = ff[ff.index <= cutoff].copy()
        ff = ff.sort_index()
        ff = ff[~ff.index.duplicated(keep="last")]
        union_idx_ff = ff.index.union(dt_idx).sort_values()
        ff_aligned = pd.to_numeric(ff["RF"], errors="coerce").reindex(union_idx_ff).ffill().reindex(dt_idx)
        ff_lag = ff_aligned.clip(lower=0.0).shift(1)

    rf_daily = dgs_lag.combine_first(ff_lag).fillna(0.0).clip(lower=0.0)
    return rf_daily.to_numpy(dtype=float)


def compute_lagged_exec_inputs(etf_df: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Compute strictly lagged (t-1) 20d ADV and 14d ATR% for TCAModelV2 and inverse-vol sizing."""
    df = etf_df[["date", "symbol", "high", "low", "close", "volume"]].copy()
    df["date"] = _normalize_dates(df["date"])
    df["symbol"] = df["symbol"].astype(str).str.upper()
    df = df.sort_values(["date", "symbol"]).drop_duplicates(subset=["date", "symbol"], keep="last")

    close = df.pivot(index="date", columns="symbol", values="close").sort_index().astype(float).shift(1)
    high = df.pivot(index="date", columns="symbol", values="high").sort_index().astype(float).shift(1)
    low = df.pivot(index="date", columns="symbol", values="low").sort_index().astype(float).shift(1)
    vol = df.pivot(index="date", columns="symbol", values="volume").sort_index().astype(float).shift(1)

    adv20 = vol.rolling(20, min_periods=5).mean().fillna(500_000.0)
    prev_c = close.shift(1)
    tr = pd.DataFrame(
        np.fmax(
            (high - low).to_numpy(dtype=float),
            np.fmax((high - prev_c).abs().to_numpy(dtype=float), (low - prev_c).abs().to_numpy(dtype=float)),
        ),
        index=close.index,
        columns=close.columns,
    )
    atr_pct = (tr.rolling(14, min_periods=5).mean() / close.clip(lower=1e-6) * 100.0).fillna(1.5).clip(0.2, 15.0)
    return adv20, atr_pct


def simulate_portfolio_from_panels(
    seg_date_idx: np.ndarray,
    open_arr: np.ndarray,
    close_arr: np.ndarray,
    adv_arr: np.ndarray,
    atr_arr: np.ndarray,
    score_mat: np.ndarray,
    *,
    rf_daily_arr: Optional[np.ndarray] = None,
    cash_daily_rates: Optional[np.ndarray] = None,
    rf_cash_yield: Optional[np.ndarray] = None,
    horizon_days: int = 60,
    top_k: int = 5,
    n_tranches: int = 1,
    tca_multiplier: float = 1.5,
    inv_vol_sizing: bool = True,
    initial_capital: float = 200_000.0,
    rebalance_mask: Optional[np.ndarray] = None,
    desk_cfg: Optional[DeskV2Config] = None,
) -> Dict[str, Any]:
    """Simulate daily-MTM long-only top-K portfolio executing at Open with TCAModelV2 friction.

    Shared single source of truth used by both aligned CPCV fold scoring and OOS
    walk-forward evaluation. When `inv_vol_sizing=True`, weights across the `m <= top_k`
    selected assets are proportional to `1 / atr_pct_14d[t-1]` scaled within `(m / top_k)`
    so unallocated slots hold cash. When `n_tranches > 1` (e.g., `6` overlapping `60d`
    tranches rebalanced every `horizon_days // n_tranches = 10` trading days), each
    tranche receives `1 / n_tranches` of target portfolio equity and rotates round-robin
    every `rebal_step`, with net-share execution at portfolio level. When `rf_daily_arr`
    (or aliases `cash_daily_rates` / `rf_cash_yield`, strictly t-1 lagged daily T-bill/RF
    return) is supplied, every trading day credits `cash_weight * rf_daily[t]` where
    `cash_weight = max(0.0, 1.0 - sum(abs(weights)))`.
    """
    n_tranches_int = int(n_tranches)
    if n_tranches_int < 1:
        raise ValueError(f"n_tranches must be >= 1, got {n_tranches}.")

    eff_rf_daily_arr = (
        rf_daily_arr
        if rf_daily_arr is not None
        else (cash_daily_rates if cash_daily_rates is not None else rf_cash_yield)
    )
    n_steps = int(len(seg_date_idx))
    if n_steps < 2:
        return {
            "equity_curve": np.array([float(initial_capital)], dtype=float),
            "daily_returns": np.empty(0, dtype=float),
            "total_tca_usd": 0.0,
            "turnover_dollars": 0.0,
            "trades": 0,
            "round_trip_pnls": [],
        }

    cfg = desk_cfg or DeskV2Config()
    n_syms = open_arr.shape[1]
    cash = float(initial_capital)
    positions = np.zeros(n_syms, dtype=float)
    last_close = np.zeros(n_syms, dtype=float)
    entry_basis = np.zeros(n_syms, dtype=float)
    eq_curve = np.empty(n_steps, dtype=float)
    total_tca_usd = 0.0
    turnover_dollars = 0.0
    trades = 0
    round_trip_pnls: List[float] = []

    eff_horizon = max(1, int(horizon_days))
    rebal_step = max(1, eff_horizon // n_tranches_int) if n_tranches_int > 1 else eff_horizon

    if rebalance_mask is None:
        rebal_set = set(range(0, n_steps, rebal_step))
    else:
        rebal_set = set(int(i) for i in np.flatnonzero(rebalance_mask))

    tranche_weights = np.zeros((n_tranches_int, n_syms), dtype=float)
    tranche_rebal_count = 0

    for step_i, t_idx in enumerate(seg_date_idx):
        row_open = open_arr[t_idx]
        row_close = close_arr[t_idx]
        row_adv = adv_arr[t_idx]
        row_vol = atr_arr[t_idx]
        eff_open_for_cash = np.where(np.isfinite(row_open) & (row_open > 0.0), row_open, last_close)

        if step_i in rebal_set:
            scores = score_mat[step_i]
            valid = np.isfinite(scores) & np.isfinite(row_open) & (row_open > 0.0) & (scores > 0.0)
            pos_idx = np.flatnonzero(valid)
            if pos_idx.size > 0:
                order = pos_idx[np.argsort(scores[pos_idx], kind="mergesort")[::-1][:top_k]]
            else:
                order = np.empty(0, dtype=int)

            eff_open = np.where(np.isfinite(row_open) & (row_open > 0.0), row_open, last_close)
            pre_eq = cash + float(np.dot(positions, eff_open))

            w_new = np.zeros(n_syms, dtype=float)
            if order.size > 0:
                if inv_vol_sizing:
                    vols = np.where(np.isfinite(row_vol[order]), np.clip(row_vol[order], 0.2, 15.0), 1.5)
                    raw_w = 1.0 / vols
                    slot_scale = float(order.size) / float(top_k)
                    weights = (raw_w / float(np.sum(raw_w))) * slot_scale
                    w_new[order] = weights
                else:
                    w_new[order] = 1.0 / float(top_k)

            if n_tranches_int == 1:
                agg_weights = w_new
            else:
                if tranche_rebal_count == 0:
                    tranche_weights[:, :] = w_new[None, :]
                else:
                    q = tranche_rebal_count % n_tranches_int
                    tranche_weights[q, :] = w_new
                tranche_rebal_count += 1
                agg_weights = np.mean(tranche_weights, axis=0)

            target_notional = pre_eq * agg_weights

            # Step 1: Execute sells / reductions first to free cash.
            for s in np.flatnonzero(positions > 0.0):
                px_o = float(eff_open[s])
                if px_o <= 0.0:
                    continue
                sh_held = float(positions[s])
                desired_sh = math.floor(target_notional[s] / px_o)
                sell_sh = sh_held - desired_sh
                if sell_sh >= 1.0:
                    v_s = float(row_vol[s]) if np.isfinite(row_vol[s]) else 1.5
                    a_s = float(row_adv[s]) if np.isfinite(row_adv[s]) else 500_000.0
                    tca = TCAModelV2.calculate_execution_costs(
                        asset_class="Equities",
                        side="SELL",
                        quantity=sell_sh,
                        price=px_o,
                        daily_volatility_pct=v_s,
                        average_daily_volume=a_s,
                        config=cfg,
                    )
                    fee = float(tca["total_friction_usd"]) * float(tca_multiplier)
                    cash += sell_sh * px_o - fee
                    total_tca_usd += fee
                    turnover_dollars += sell_sh * px_o
                    trades += 1
                    avg_cost = float(entry_basis[s]) if entry_basis[s] > 0.0 else px_o
                    round_trip_pnls.append((px_o - avg_cost) * sell_sh - fee)
                    rem = sh_held - sell_sh
                    if rem < 1e-6:
                        positions[s] = 0.0
                        entry_basis[s] = 0.0
                    else:
                        positions[s] = rem

            # Step 2: Execute buys / additions with available cash (prioritize current tranche order).
            buy_candidates: List[int] = [int(s) for s in order]
            if n_tranches_int > 1:
                order_set = set(buy_candidates)
                extra_pos = [
                    int(s)
                    for s in np.flatnonzero(target_notional > 0.0)
                    if int(s) not in order_set and np.isfinite(row_open[s]) and row_open[s] > 0.0
                ]
                extra_pos.sort(key=lambda s: float(target_notional[s]), reverse=True)
                buy_candidates.extend(extra_pos)

            for s in buy_candidates:
                px_o = float(row_open[s])
                sh_held = float(positions[s])
                desired_sh = math.floor(target_notional[s] / px_o)
                buy_sh = desired_sh - sh_held
                if buy_sh < 1.0:
                    continue
                v_s = float(row_vol[s]) if np.isfinite(row_vol[s]) else 1.5
                a_s = float(row_adv[s]) if np.isfinite(row_adv[s]) else 500_000.0
                tca = TCAModelV2.calculate_execution_costs(
                    asset_class="Equities",
                    side="BUY",
                    quantity=buy_sh,
                    price=px_o,
                    daily_volatility_pct=v_s,
                    average_daily_volume=a_s,
                    config=cfg,
                )
                fee = float(tca["total_friction_usd"]) * float(tca_multiplier)
                while buy_sh >= 1.0 and (buy_sh * px_o + fee) > cash:
                    buy_sh -= 1.0
                    if buy_sh < 1.0:
                        break
                    tca = TCAModelV2.calculate_execution_costs(
                        asset_class="Equities",
                        side="BUY",
                        quantity=buy_sh,
                        price=px_o,
                        daily_volatility_pct=v_s,
                        average_daily_volume=a_s,
                        config=cfg,
                    )
                    fee = float(tca["total_friction_usd"]) * float(tca_multiplier)
                if buy_sh < 1.0:
                    continue
                cash -= buy_sh * px_o + fee
                total_tca_usd += fee
                turnover_dollars += buy_sh * px_o
                trades += 1
                prev_cost = float(entry_basis[s]) if entry_basis[s] > 0.0 else px_o
                new_sh = sh_held + buy_sh
                entry_basis[s] = (prev_cost * sh_held + (buy_sh * px_o + fee)) / new_sh
                positions[s] = new_sh

        if step_i > 0 and eff_rf_daily_arr is not None:
            rf_t = float(eff_rf_daily_arr[t_idx])
            if math.isfinite(rf_t) and rf_t > 0.0:
                ref_px = eff_open_for_cash if step_i in rebal_set else last_close
                port_val = cash + float(np.dot(positions, ref_px))
                if port_val > 0.0:
                    weights = (positions * ref_px) / port_val
                    cash_weight = max(0.0, 1.0 - float(np.sum(np.abs(weights))))
                    cash += port_val * cash_weight * rf_t

        upd = np.isfinite(row_close) & (row_close > 0.0)
        last_close = np.where(upd, row_close, last_close)
        eq_curve[step_i] = cash + float(np.dot(positions, last_close))

    daily_rets = np.diff(eq_curve) / np.maximum(1e-9, eq_curve[:-1])
    return {
        "equity_curve": eq_curve,
        "daily_returns": daily_rets,
        "total_tca_usd": float(total_tca_usd),
        "turnover_dollars": float(turnover_dollars),
        "trades": int(trades),
        "round_trip_pnls": round_trip_pnls,
    }


def _score_predictions_by_date(
    dates: np.ndarray,
    y_true: np.ndarray,
    y_pred: np.ndarray,
    *,
    horizon_days: int,
    top_k: int = 5,
    n_tranches: int = 1,
    round_trip_cost_bps: float = 12.0,
) -> float:
    """Compute annualized strategy Sharpe across unique dates using non-overlapping `H`-day sleeves."""
    unique_dates = np.unique(dates)
    if unique_dates.size < max(2, horizon_days):
        return 0.0

    # Group row indices by date once via sorted order.
    order = np.argsort(dates, kind="mergesort")
    d_sorted = dates[order]
    y_t = y_true[order]
    y_p = y_pred[order]
    boundaries = np.flatnonzero(d_sorted[1:] != d_sorted[:-1]) + 1
    starts = np.concatenate([[0], boundaries])
    ends = np.concatenate([boundaries, [d_sorted.size]])

    # Step by horizon_days for non-overlapping holding periods; deduct conservative TCA drag per rebalance.
    cost_dec = float(round_trip_cost_bps) / 10000.0
    period_rets: List[float] = []
    prev_selected: set[int] = set()
    for pos in range(0, starts.size, max(1, horizon_days)):
        lo, hi = int(starts[pos]), int(ends[pos])
        preds = y_p[lo:hi]
        trues = y_t[lo:hi]
        pos_idx = np.flatnonzero(preds > 0.0)
        if pos_idx.size == 0:
            turnover = 1.0 if prev_selected else 0.0
            period_rets.append(-turnover * (cost_dec / 2.0))
            prev_selected = set()
            continue
        k = min(top_k, pos_idx.size)
        ranked = pos_idx[np.argsort(preds[pos_idx])[::-1][:k]]
        cur_set = set(int(i) for i in ranked)
        n_changed = len(cur_set.symmetric_difference(prev_selected))
        turnover = float(n_changed) / float(max(k, len(prev_selected), 1))
        gross = float(np.mean(trues[ranked]))
        # Scale cost proportionally to traded notional fraction (half-cost per side).
        net = gross - turnover * (cost_dec / 2.0)
        period_rets.append(net)
        prev_selected = cur_set

    arr = np.asarray(period_rets, dtype=float)
    if arr.size < 2:
        return 0.0
    std = float(np.std(arr, ddof=1))
    if std <= 1e-12:
        return 0.0
    periods_per_year = 252.0 / float(max(1, horizon_days))
    return float((np.mean(arr) / std) * math.sqrt(periods_per_year))


def log_experiment_trial(record: Dict[str, Any], log_path: Path | str) -> Dict[str, Any]:
    """Append a single immutable trial record to `experiment_trials.jsonl` and return it."""
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = count_experiment_trials(path)
    entry = dict(record)
    entry.setdefault("trial_id", f"trial-{existing + 1:04d}-{uuid.uuid4().hex[:8]}")
    entry.setdefault("timestamp_utc", dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    line = json.dumps(entry, sort_keys=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return entry


def count_experiment_trials(log_path: Path | str) -> int:
    """Count total logged trials in `experiment_trials.jsonl` (never undercounts)."""
    path = Path(log_path)
    if not path.exists():
        return 0
    count = 0
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                count += 1
    return count


def evaluate_candidates_cpcv(
    panel_df: pd.DataFrame,
    *,
    candidates: Optional[Sequence[ModelCandidate]] = None,
    feature_names: Sequence[str] = FEATURE_NAMES,
    target_col: str = "target_fwd_ret",
    horizon_days: int = 20,
    n_groups: int = 10,
    k_test_groups: int = 2,
    purge_bars: Optional[int] = None,
    embargo_bars: Optional[int] = None,
    top_k: int = 5,
    n_tranches: int = 1,
    round_trip_cost_bps: float = 12.0,
    etf_df: Optional[pd.DataFrame] = None,
    macro_df: Optional[pd.DataFrame] = None,
    ff_factors_df: Optional[pd.DataFrame] = None,
    tca_multiplier: float = 1.5,
    trend_dist50_min: Optional[float] = 0.0,
    inv_vol_sizing: bool = True,
    initial_capital: float = 200_000.0,
    trials_log_path: Optional[Path | str] = None,
    holdout_locked: bool = True,
) -> Dict[str, Any]:
    """Evaluate regularized candidates via date-level purged & embargoed CPCV.

    Splitting strictly on unique trading dates guarantees zero cross-sectional AND
    zero temporal leakage across train/test masks. When `etf_df` is supplied, every
    CPCV split is scored using `simulate_portfolio_from_panels` (realized daily-MTM
    net-of-TCA portfolio returns with identical rebalance cadence, trend gate, cash
    drag, and inverse-volatility sizing to the OOS walk-forward simulator). Every
    candidate trial is appended immutably to `trials_log_path` when supplied.
    """
    cands = list(candidates) if candidates is not None else default_model_candidates()
    if len(cands) < 2:
        raise ValueError("evaluate_candidates_cpcv requires at least 2 candidates to compute PBO.")
    if int(n_tranches) < 1:
        raise ValueError(f"n_tranches must be >= 1, got {n_tranches}.")

    eff_purge = int(purge_bars) if purge_bars is not None else max(5, int(horizon_days))
    eff_embargo = int(embargo_bars) if embargo_bars is not None else max(5, int(horizon_days))

    clean = panel_df.dropna(subset=list(feature_names) + [target_col]).copy()
    clean["date"] = _normalize_dates(clean["date"])
    clean = clean.sort_values(["date", "symbol"]).reset_index(drop=True)

    unique_dates = np.sort(clean["date"].unique())
    date_codes = np.searchsorted(unique_dates, clean["date"].to_numpy())
    x_all = clean[list(feature_names)].to_numpy(dtype=float)
    y_all = clean[target_col].to_numpy(dtype=float)

    use_portfolio_sim = etf_df is not None
    if use_portfolio_sim:
        max_panel_dt = pd.Timestamp(unique_dates[-1])
        panels = _pivot_etf_wide(etf_df, end_date=max_panel_dt)
        exec_dates = panels["open"].index
        exec_syms = list(panels["open"].columns)
        adv20_w, atr_pct_w = compute_lagged_exec_inputs(
            etf_df[_normalize_dates(etf_df["date"]) <= max_panel_dt]
        )
        open_arr = panels["open"].to_numpy(dtype=float)
        close_arr = panels["close"].to_numpy(dtype=float)
        adv_arr = adv20_w.reindex(index=exec_dates, columns=exec_syms).fillna(500_000.0).to_numpy(dtype=float)
        atr_arr = atr_pct_w.reindex(index=exec_dates, columns=exec_syms).fillna(1.5).to_numpy(dtype=float)

        if ff_factors_df is not None and not ff_factors_df.empty and "RF" in ff_factors_df.columns:
            ff_tmp = ff_factors_df.copy()
            ff_tmp["date"] = _normalize_dates(ff_tmp["date"])
            rf_s = (
                pd.to_numeric(ff_tmp.set_index("date")["RF"], errors="coerce")
                .sort_index()
                .reindex(exec_dates)
                .ffill()
                .fillna(0.0)
            )
            rf_arr = rf_s.to_numpy(dtype=float)
        else:
            rf_arr = np.zeros(len(exec_dates), dtype=float)

        rf_lag_arr = compute_lagged_rf_daily(
            exec_dates,
            macro_df=macro_df,
            ff_factors_df=ff_factors_df,
            end_date=max_panel_dt,
        )

        date_to_gidx = {pd.Timestamp(d): i for i, d in enumerate(exec_dates)}
        sym_to_sidx = {s: i for i, s in enumerate(exec_syms)}
        u_to_gidx = np.array([date_to_gidx[pd.Timestamp(d)] for d in unique_dates], dtype=int)
        row_sidx = np.array([sym_to_sidx[str(s).upper()] for s in clean["symbol"]], dtype=int)
        d50_all = clean["dist_50dma"].to_numpy(dtype=float) if "dist_50dma" in clean.columns else np.ones(len(clean), dtype=float)
        desk_cfg = DeskV2Config()

    splits = generate_cpcv_splits(
        n_obs=int(unique_dates.size),
        n_groups=n_groups,
        k_test_groups=k_test_groups,
        purge_bars=eff_purge,
        embargo_bars=eff_embargo,
    )
    n_splits = len(splits)
    n_configs = len(cands)

    is_scores = np.zeros((n_splits, n_configs), dtype=float)
    oos_scores = np.zeros((n_splits, n_configs), dtype=float)

    def _score_mask_portfolio(
        mask_dates_bool: np.ndarray,
        preds: np.ndarray,
        rows_mask: np.ndarray,
        *,
        cand_n_tranches: int = 1,
    ) -> float:
        u_pos = np.flatnonzero(mask_dates_bool)
        if u_pos.size < 3:
            return 0.0
        gaps = np.flatnonzero(np.diff(u_pos) > 1) + 1
        bounds = np.concatenate([[0], gaps, [u_pos.size]])

        gated = preds if trend_dist50_min is None else np.where(d50_all[rows_mask] > float(trend_dist50_min), preds, -1.0)
        dense_scores = np.full((len(unique_dates), len(exec_syms)), np.nan, dtype=float)
        dense_scores[date_codes[rows_mask], row_sidx[rows_mask]] = gated

        seg_rets: List[np.ndarray] = []
        seg_rfs: List[np.ndarray] = []
        for b_i in range(len(bounds) - 1):
            sl = slice(int(bounds[b_i]), int(bounds[b_i + 1]))
            seg_u = u_pos[sl]
            seg_g = u_to_gidx[seg_u]
            if seg_g.size < 3:
                continue
            sim = simulate_portfolio_from_panels(
                seg_g,
                open_arr,
                close_arr,
                adv_arr,
                atr_arr,
                dense_scores[seg_u],
                rf_daily_arr=rf_lag_arr,
                horizon_days=horizon_days,
                top_k=top_k,
                n_tranches=cand_n_tranches,
                tca_multiplier=tca_multiplier,
                inv_vol_sizing=inv_vol_sizing,
                initial_capital=initial_capital,
                desk_cfg=desk_cfg,
            )
            if sim["daily_returns"].size > 0:
                seg_rets.append(sim["daily_returns"])
                seg_rfs.append(rf_arr[seg_g[1:]])

        if not seg_rets:
            return 0.0
        r_cat = np.concatenate(seg_rets)
        rf_cat = np.concatenate(seg_rfs)
        if r_cat.size < 2:
            return 0.0
        std = float(np.std(r_cat, ddof=1))
        if std <= 1e-12:
            return 0.0
        return float((np.mean(r_cat - rf_cat) / std) * math.sqrt(252.0))

    for s_idx, (tr_date_mask, te_date_mask) in enumerate(splits):
        tr_rows = tr_date_mask[date_codes]
        te_rows = te_date_mask[date_codes]
        x_tr, y_tr, d_tr = x_all[tr_rows], y_all[tr_rows], date_codes[tr_rows]
        x_te, y_te, d_te = x_all[te_rows], y_all[te_rows], date_codes[te_rows]

        for c_idx, cand in enumerate(cands):
            cand_n_tranches = int(cand.hyperparams.get("n_tranches", n_tranches))
            model = build_model(cand.model_type, cand.hyperparams, feature_names=feature_names)
            model.fit(x_tr, y_tr)
            if isinstance(model, EnsembleAlphaModel):
                pred_tr = model.predict(x_tr, dates=d_tr)
                pred_te = model.predict(x_te, dates=d_te)
            else:
                pred_tr = model.predict(x_tr)
                pred_te = model.predict(x_te)
            if use_portfolio_sim:
                is_scores[s_idx, c_idx] = _score_mask_portfolio(
                    tr_date_mask, pred_tr, tr_rows, cand_n_tranches=cand_n_tranches
                )
                oos_scores[s_idx, c_idx] = _score_mask_portfolio(
                    te_date_mask, pred_te, te_rows, cand_n_tranches=cand_n_tranches
                )
            else:
                is_scores[s_idx, c_idx] = _score_predictions_by_date(
                    d_tr, y_tr, pred_tr, horizon_days=horizon_days, top_k=top_k, round_trip_cost_bps=round_trip_cost_bps
                )
                oos_scores[s_idx, c_idx] = _score_predictions_by_date(
                    d_te, y_te, pred_te, horizon_days=horizon_days, top_k=top_k, round_trip_cost_bps=round_trip_cost_bps
                )

    pbo = compute_pbo(is_scores, oos_scores)
    summaries: List[Dict[str, Any]] = []
    train_start = str(pd.Timestamp(unique_dates[0]))[:10]
    train_end = str(pd.Timestamp(unique_dates[-1]))[:10]

    for c_idx, cand in enumerate(cands):
        mean_is = float(np.mean(is_scores[:, c_idx]))
        mean_oos = float(np.mean(oos_scores[:, c_idx]))
        median_oos = float(np.median(oos_scores[:, c_idx]))
        std_oos = float(np.std(oos_scores[:, c_idx], ddof=1)) if n_splits > 1 else 0.0
        pos_pct = float(np.mean(oos_scores[:, c_idx] > 0.0) * 100.0)
        cand_n_tranches = int(cand.hyperparams.get("n_tranches", n_tranches))
        summary: Dict[str, Any] = {
            "config_index": c_idx,
            "model_type": cand.model_type,
            "hyperparams": dict(cand.hyperparams),
            "horizon_days": int(horizon_days),
            "n_tranches": int(cand_n_tranches),
            "feature_names": list(feature_names),
            "n_splits": int(n_splits),
            "n_groups": int(n_groups),
            "k_test_groups": int(k_test_groups),
            "purge_bars": int(eff_purge),
            "embargo_bars": int(eff_embargo),
            "evaluation_mode": "aligned_daily_portfolio" if use_portfolio_sim else "period_block_proxy",
            "tca_multiplier": float(tca_multiplier) if use_portfolio_sim else None,
            "inv_vol_sizing": bool(inv_vol_sizing) if use_portfolio_sim else None,
            "mean_is_sharpe": round(mean_is, 6),
            "mean_oos_sharpe": round(mean_oos, 6),
            "median_oos_sharpe": round(median_oos, 6),
            "std_oos_sharpe": round(std_oos, 6),
            "oos_positive_split_pct": round(pos_pct, 2),
            "train_window": {"start": train_start, "end": train_end},
            "holdout_locked": bool(holdout_locked),
        }
        if trials_log_path is not None:
            logged = log_experiment_trial(summary, trials_log_path)
            summary["trial_id"] = logged["trial_id"]
        summaries.append(summary)

    # Select winner deterministically by highest mean CPCV OOS Sharpe (tie-break by median, then config_index).
    best_idx = max(
        range(n_configs),
        key=lambda i: (summaries[i]["mean_oos_sharpe"], summaries[i]["median_oos_sharpe"], -i),
    )
    total_trials = count_experiment_trials(trials_log_path) if trials_log_path is not None else n_configs

    return {
        "best_index": int(best_idx),
        "best_candidate": cands[best_idx],
        "best_summary": summaries[best_idx],
        "candidate_summaries": summaries,
        "pbo": float(pbo),
        "is_scores": is_scores,
        "oos_scores": oos_scores,
        "n_splits": int(n_splits),
        "n_trials_logged_run": int(n_configs),
        "n_trials_total": int(total_trials),
        "train_window": {"start": train_start, "end": train_end, "n_dates": int(unique_dates.size), "n_rows": int(len(clean))},
    }


def _canonical_payload_digest(payload: Dict[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "artifact_sha256"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def export_model_artifact(
    model: AlphaModel,
    path: Path | str,
    *,
    feature_names: Sequence[str] = FEATURE_NAMES,
    horizon_days: int = 20,
    train_window: Dict[str, Any],
    validation_summary: Dict[str, Any],
    holdout_gate: Dict[str, Any],
    holdout_locked: bool = True,
    macro_t10y2y_available: bool = False,
    data_sources: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Export frozen immutable Cold Path JSON artifact with SHA-256 integrity hash."""
    state = model.export_state()
    artifact: Dict[str, Any] = {
        "schema_version": ARTIFACT_SCHEMA_VERSION,
        "created_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model_type": model.model_type,
        "hyperparams": model.get_hyperparams(),
        "horizon_days": int(horizon_days),
        "feature_names": list(feature_names),
        "scaler": state["scaler"],
        "parameters": state["parameters"],
        "train_window": dict(train_window),
        "holdout_locked": bool(holdout_locked),
        "macro_t10y2y_available": bool(macro_t10y2y_available),
        "data_sources": dict(data_sources or {}),
        "validation_summary": dict(validation_summary),
        "holdout_gate": dict(holdout_gate),
    }
    artifact["artifact_sha256"] = _canonical_payload_digest(artifact)

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(target.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(artifact, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp_path, target)
    return artifact


def load_model_artifact(path: Path | str, *, verify_hash: bool = True) -> Tuple[AlphaModel, Dict[str, Any]]:
    """Load and verify a frozen Cold Path alpha model JSON artifact deterministically."""
    target = Path(path)
    with open(target, "r", encoding="utf-8") as fh:
        artifact = json.load(fh)

    if verify_hash:
        expected = artifact.get("artifact_sha256")
        actual = _canonical_payload_digest(artifact)
        if not expected or expected != actual:
            raise ValueError(
                f"Model artifact SHA-256 mismatch for {target}: expected {expected!r}, computed {actual!r}."
            )

    model_type = str(artifact["model_type"])
    hyperparams = dict(artifact["hyperparams"])
    state = {"scaler": artifact.get("scaler"), "parameters": artifact["parameters"]}
    if model_type == "xs_momentum_rule":
        model: AlphaModel = ZeroParamMomentumAlphaModel.from_state(hyperparams, state)
    elif model_type == "ridge":
        model = RidgeAlphaModel.from_state(hyperparams, state)
    elif model_type == "elastic_net":
        model = ElasticNetAlphaModel.from_state(hyperparams, state)
    elif model_type == "shallow_tree":
        model = ShallowTreeAlphaModel.from_state(hyperparams, state)
    elif model_type == "ensemble":
        model = EnsembleAlphaModel.from_state(hyperparams, state)
    else:
        raise ValueError(f"Unsupported artifact model_type: {model_type}")
    return model, artifact
