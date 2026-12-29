"""
tools/risk_engine.py - Deterministic t-1 Lagged Portfolio Risk Engine (Phase 9C).

Provides institutional portfolio-level guardrails without look-ahead bias:
- Volatility targeting (`apply_volatility_target`) with optional correlation matrix
- Single-name and GICS sector gross exposure caps (`apply_exposure_caps`)
- Portfolio weighted beta collar (`apply_beta_collar`)
- Smooth continuous t-1 macro regime exposure throttle (`compute_macro_throttle`)
- Daily loss and trailing drawdown circuit breaker (`evaluate_drawdown_circuit_breaker`)
- Read-only telemetry builder for DeskBridge (`build_risk_telemetry`)
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence as AbcSequence
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from tools.risk_budget import get_gics_sector


def _clean_float(value: Any, default: float = 0.0) -> float:
    """Convert value to a finite float or return default."""
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
        if not math.isfinite(num):
            return default
        return num
    except (TypeError, ValueError):
        return default


def _clean_optional_float(value: Any) -> Optional[float]:
    """Convert value to a finite float or return None if missing/non-finite."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
        if not math.isfinite(num):
            return None
        return num
    except (TypeError, ValueError):
        return None


def _coerce_weights_and_vols(
    weights: Any,
    asset_vols: Any,
) -> Tuple[List[str], np.ndarray, np.ndarray]:
    """Normalize dict, pandas Series, or array-like weights and vols into aligned vectors."""
    if weights is None:
        return [], np.zeros(0, dtype=float), np.zeros(0, dtype=float)

    if isinstance(weights, Mapping):
        keys = [str(k) for k in weights.keys()]
        w_vals = [_clean_float(weights[k], 0.0) for k in weights.keys()]
    elif hasattr(weights, "index") and hasattr(weights, "to_numpy"):
        keys = [str(k) for k in weights.index]
        w_vals = [_clean_float(v, 0.0) for v in weights.to_numpy()]
    elif isinstance(weights, (AbcSequence, np.ndarray)) and not isinstance(weights, (str, bytes)):
        raw_seq = list(weights)
        if isinstance(asset_vols, Mapping) and len(asset_vols) == len(raw_seq):
            keys = [str(k) for k in asset_vols.keys()]
        else:
            keys = [str(i) for i in range(len(raw_seq))]
        w_vals = [_clean_float(v, 0.0) for v in raw_seq]
    else:
        return [], np.zeros(0, dtype=float), np.zeros(0, dtype=float)

    n = len(keys)
    if n == 0:
        return [], np.zeros(0, dtype=float), np.zeros(0, dtype=float)

    v_vals = np.zeros(n, dtype=float)
    if isinstance(asset_vols, Mapping):
        for i, k in enumerate(keys):
            v = _clean_float(asset_vols.get(k), 0.0)
            v_vals[i] = v if v > 0.0 else 0.0
    elif hasattr(asset_vols, "index") and hasattr(asset_vols, "to_numpy"):
        vol_map = {str(idx): val for idx, val in zip(asset_vols.index, asset_vols.to_numpy())}
        if all(k in vol_map for k in keys):
            for i, k in enumerate(keys):
                v = _clean_float(vol_map[k], 0.0)
                v_vals[i] = v if v > 0.0 else 0.0
        else:
            raw_v = list(asset_vols.to_numpy())
            for i in range(min(n, len(raw_v))):
                v = _clean_float(raw_v[i], 0.0)
                v_vals[i] = v if v > 0.0 else 0.0
    elif isinstance(asset_vols, (AbcSequence, np.ndarray)) and not isinstance(asset_vols, (str, bytes)):
        raw_v = list(asset_vols)
        for i in range(min(n, len(raw_v))):
            v = _clean_float(raw_v[i], 0.0)
            v_vals[i] = v if v > 0.0 else 0.0

    return keys, np.asarray(w_vals, dtype=float), v_vals


def _coerce_corr_matrix(corr_matrix: Any, keys: List[str]) -> Optional[np.ndarray]:
    """Normalize DataFrame, nested dict, or array-like correlation matrix to (n, n) float array."""
    n = len(keys)
    if corr_matrix is None or n == 0:
        return None

    mat = np.eye(n, dtype=float)
    if hasattr(corr_matrix, "loc") and hasattr(corr_matrix, "columns"):
        for i, ki in enumerate(keys):
            for j, kj in enumerate(keys):
                if i == j:
                    mat[i, j] = 1.0
                elif ki in corr_matrix.index and kj in corr_matrix.columns:
                    val = _clean_float(corr_matrix.loc[ki, kj], 0.0)
                    mat[i, j] = float(np.clip(val, -1.0, 1.0))
    elif isinstance(corr_matrix, Mapping):
        for i, ki in enumerate(keys):
            row = corr_matrix.get(ki)
            for j, kj in enumerate(keys):
                if i == j:
                    mat[i, j] = 1.0
                elif isinstance(row, Mapping) and kj in row:
                    val = _clean_float(row.get(kj), 0.0)
                    mat[i, j] = float(np.clip(val, -1.0, 1.0))
                elif (ki, kj) in corr_matrix:
                    val = _clean_float(corr_matrix.get((ki, kj)), 0.0)
                    mat[i, j] = float(np.clip(val, -1.0, 1.0))
    else:
        arr = np.asarray(corr_matrix, dtype=float)
        if arr.ndim != 2 or arr.shape != (n, n):
            return None
        clean = np.where(np.isfinite(arr), np.clip(arr, -1.0, 1.0), 0.0)
        np.fill_diagonal(clean, 1.0)
        mat = clean

    sym = 0.5 * (mat + mat.T)
    np.fill_diagonal(sym, 1.0)
    return sym


class PortfolioRiskConfig(BaseModel):
    """Pydantic v2 configuration for deterministic t-1 portfolio risk guardrails."""

    model_config = ConfigDict(frozen=False, extra="ignore")

    target_ann_vol: float = Field(default=0.11, gt=0.0, le=2.0)
    max_leverage: float = Field(default=1.0, gt=0.0, le=5.0)
    max_net_exposure: Optional[float] = Field(default=None, gt=0.0, le=5.0)
    max_single_weight: float = Field(default=0.25, gt=0.0, le=1.0)
    max_sector_weight: float = Field(default=0.40, gt=0.0, le=1.0)
    min_beta: float = Field(default=-0.10, ge=-5.0, le=5.0)
    max_beta: float = Field(default=0.85, ge=-5.0, le=5.0)
    daily_loss_limit: float = Field(default=-0.03, ge=-1.0, le=0.0)
    max_trailing_dd: float = Field(default=-0.12, ge=-1.0, le=0.0)
    macro_throttle_floor: float = Field(default=0.25, ge=0.0, le=1.0)
    macro_throttle_ceiling: float = Field(default=1.0, ge=0.0, le=1.0)


class PortfolioRiskEngine:
    """Deterministic portfolio-level risk engine using strictly t-1 lagged state."""

    def __init__(self, config: Optional[PortfolioRiskConfig] = None) -> None:
        self.config = config or PortfolioRiskConfig()

    def apply_volatility_target(
        self,
        weights: Dict[str, float],
        asset_vols: Dict[str, float],
        target_ann_vol: Optional[float] = None,
        max_leverage: Optional[float] = None,
        corr_matrix: Optional[Any] = None,
    ) -> Dict[str, float]:
        """Scale portfolio weights to target annualized volatility, capped by max_leverage."""
        keys, w_vec, v_vec = _coerce_weights_and_vols(weights, asset_vols)
        if not keys:
            return {}

        tgt_vol = _clean_float(
            target_ann_vol if target_ann_vol is not None else self.config.target_ann_vol,
            self.config.target_ann_vol,
        )
        max_lev = _clean_float(
            max_leverage if max_leverage is not None else self.config.max_leverage,
            self.config.max_leverage,
        )
        if tgt_vol <= 0.0 or max_lev <= 0.0:
            return {k: 0.0 for k in keys}

        corr = _coerce_corr_matrix(corr_matrix, keys)
        if corr is not None:
            cov = np.outer(v_vec, v_vec) * corr
            port_var = float(w_vec @ cov @ w_vec)
        else:
            port_var = float(np.sum((w_vec * v_vec) ** 2))

        port_vol = math.sqrt(max(0.0, port_var))
        if port_vol > 1e-12:
            scaled = w_vec * (tgt_vol / port_vol)
        else:
            scaled = w_vec.copy()

        gross = float(np.sum(np.abs(scaled)))
        if gross > max_lev and gross > 1e-12:
            scaled = scaled * (max_lev / gross)

        return {k: round(float(val), 8) for k, val in zip(keys, scaled)}

    def apply_exposure_caps(
        self,
        weights: Dict[str, float],
        sector_map: Optional[Dict[str, str]] = None,
        max_single_weight: Optional[float] = None,
        max_sector_weight: Optional[float] = None,
    ) -> Dict[str, float]:
        """Enforce single-name and GICS sector gross weight limits while preserving direction."""
        if not weights:
            return {}

        single_cap = abs(
            _clean_float(
                max_single_weight if max_single_weight is not None else self.config.max_single_weight,
                self.config.max_single_weight,
            )
        )
        sector_cap = abs(
            _clean_float(
                max_sector_weight if max_sector_weight is not None else self.config.max_sector_weight,
                self.config.max_sector_weight,
            )
        )

        capped: Dict[str, float] = {}
        sector_buckets: Dict[str, List[str]] = {}
        for raw_sym, raw_w in weights.items():
            sym = str(raw_sym)
            w = _clean_float(raw_w, 0.0)
            if abs(w) > single_cap:
                w = math.copysign(single_cap, w)
            capped[sym] = w
            sec = get_gics_sector(sym, custom_sector_map=sector_map)
            sector_buckets.setdefault(sec, []).append(sym)

        for syms in sector_buckets.values():
            sector_gross = sum(abs(capped[s]) for s in syms)
            if sector_gross > sector_cap and sector_gross > 1e-12:
                scale = sector_cap / sector_gross
                for s in syms:
                    capped[s] = capped[s] * scale

        return {k: round(float(v), 8) for k, v in capped.items()}

    def apply_beta_collar(
        self,
        weights: Dict[str, float],
        asset_betas: Dict[str, float],
        min_beta: Optional[float] = None,
        max_beta: Optional[float] = None,
    ) -> Dict[str, float]:
        """Scale weights cleanly so portfolio weighted beta sits inside [min_beta, max_beta]."""
        if not weights:
            return {}

        lo = _clean_float(min_beta if min_beta is not None else self.config.min_beta, self.config.min_beta)
        hi = _clean_float(max_beta if max_beta is not None else self.config.max_beta, self.config.max_beta)
        if lo > hi:
            lo, hi = hi, lo

        clean_w: Dict[str, float] = {str(k): _clean_float(v, 0.0) for k, v in weights.items()}
        betas: Dict[str, float] = {}
        for k in clean_w:
            raw_b = asset_betas.get(k) if isinstance(asset_betas, Mapping) else None
            b_val = _clean_optional_float(raw_b)
            betas[k] = b_val if b_val is not None else 1.0

        port_beta = sum(clean_w[k] * betas[k] for k in clean_w)
        if lo - 1e-12 <= port_beta <= hi + 1e-12:
            return {k: round(float(v), 8) for k, v in clean_w.items()}

        if port_beta > hi:
            if hi > 0.0 and port_beta > 1e-12:
                scale = hi / port_beta
                return {k: round(float(v * scale), 8) for k, v in clean_w.items()}
            if hi == 0.0:
                return {k: 0.0 for k in clean_w}
        elif port_beta < lo:
            if lo < 0.0 and port_beta < -1e-12:
                scale = lo / port_beta
                return {k: round(float(v * scale), 8) for k, v in clean_w.items()}
            if lo > 0.0 and port_beta > 1e-12:
                scale = lo / port_beta
                return {k: round(float(v * scale), 8) for k, v in clean_w.items()}
            if lo == 0.0:
                return {k: 0.0 for k in clean_w}

        return {k: 0.0 for k in clean_w}

    def compute_macro_throttle(
        self,
        vix_t1: Optional[float],
        t10y2y_t1: Optional[float],
    ) -> float:
        """
        Compute smooth continuous gross-exposure multiplier in [0.25, 1.0]
        from strictly t-1 lagged VIXCLS and T10Y2Y.
        """
        vix = _clean_optional_float(vix_t1)
        curve = _clean_optional_float(t10y2y_t1)

        if vix is None and curve is None:
            return float(self.config.macro_throttle_ceiling)

        vix_mult = 1.0
        if vix is not None:
            vix_arg = max(-60.0, min(60.0, -(vix - 26.0) / 5.0))
            vix_stress = 1.0 / (1.0 + math.exp(vix_arg))
            vix_mult = 1.0 - 0.65 * vix_stress

        curve_mult = 1.0
        if curve is not None:
            curve_arg = max(-60.0, min(60.0, (curve + 0.30) / 0.35))
            curve_stress = 1.0 / (1.0 + math.exp(curve_arg))
            curve_mult = 1.0 - 0.30 * curve_stress

        floor = float(self.config.macro_throttle_floor)
        ceil = float(self.config.macro_throttle_ceiling)
        raw = vix_mult * curve_mult
        return round(float(max(floor, min(ceil, raw))), 6)

    def evaluate_drawdown_circuit_breaker(
        self,
        equity_curve: Sequence[float],
        daily_loss_limit: Optional[float] = None,
        max_trailing_dd: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Evaluate 1-day loss and peak-to-trough trailing drawdown circuit breakers."""
        daily_lim = -abs(
            _clean_float(
                daily_loss_limit if daily_loss_limit is not None else self.config.daily_loss_limit,
                self.config.daily_loss_limit,
            )
        )
        max_dd_lim = -abs(
            _clean_float(
                max_trailing_dd if max_trailing_dd is not None else self.config.max_trailing_dd,
                self.config.max_trailing_dd,
            )
        )

        clean_curve = [
            float(val)
            for val in (equity_curve or [])
            if _clean_optional_float(val) is not None and float(val) > 0.0
        ]

        if not clean_curve:
            return {
                "triggered": False,
                "reason": "Insufficient equity curve history",
                "target_exposure_scale": 1.0,
                "daily_return": 0.0,
                "trailing_drawdown": 0.0,
            }

        if len(clean_curve) == 1:
            return {
                "triggered": False,
                "reason": "OK",
                "target_exposure_scale": 1.0,
                "daily_return": 0.0,
                "trailing_drawdown": 0.0,
            }

        prev_eq = clean_curve[-2]
        curr_eq = clean_curve[-1]
        peak_eq = max(clean_curve)

        daily_return = (curr_eq - prev_eq) / prev_eq if prev_eq > 0.0 else 0.0
        trailing_dd = (curr_eq - peak_eq) / peak_eq if peak_eq > 0.0 else 0.0

        reasons: List[str] = []
        if daily_return <= daily_lim:
            reasons.append(f"DAILY_LOSS_LIMIT: {daily_return:.4%} <= {daily_lim:.2%}")
        if trailing_dd <= max_dd_lim:
            reasons.append(f"MAX_TRAILING_DRAWDOWN: {trailing_dd:.4%} <= {max_dd_lim:.2%}")

        triggered = len(reasons) > 0
        return {
            "triggered": triggered,
            "reason": "; ".join(reasons) if reasons else "OK",
            "target_exposure_scale": 0.0 if triggered else 1.0,
            "daily_return": round(float(daily_return), 6),
            "trailing_drawdown": round(float(trailing_dd), 6),
        }

    def build_risk_telemetry(
        self,
        desk_state: Dict[str, Any],
        macro_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build read-only risk telemetry payload for DeskBridge."""
        return build_risk_telemetry(desk_state, macro_snapshot=macro_snapshot, config=self.config)

    def _compute_portfolio_vol(
        self,
        weights: Dict[str, float],
        asset_vols: Dict[str, float],
        corr_matrix: Optional[Any] = None,
    ) -> float:
        """Compute annualized portfolio volatility using diagonal or correlated covariance."""
        keys, w_vec, v_vec = _coerce_weights_and_vols(weights, asset_vols)
        if not keys:
            return 0.0
        corr = _coerce_corr_matrix(corr_matrix, keys)
        if corr is not None:
            cov = np.outer(v_vec, v_vec) * corr
            port_var = float(w_vec @ cov @ w_vec)
        else:
            port_var = float(np.sum((w_vec * v_vec) ** 2))
        return math.sqrt(max(0.0, port_var))

    def evaluate_pre_trade_gate(
        self,
        *,
        symbol: str,
        side: str,
        proposed_notional_usd: float,
        entry_price: float,
        current_weights: Optional[Mapping[str, float]] = None,
        positions: Optional[Sequence[Dict[str, Any]]] = None,
        equity_usd: float = 100_000.0,
        asset_vols: Optional[Mapping[str, float]] = None,
        candidate_ann_vol: Optional[float] = None,
        corr_matrix: Optional[Any] = None,
        sector_map: Optional[Dict[str, str]] = None,
        macro_snapshot: Optional[Dict[str, Any]] = None,
        vix_t1: Optional[float] = None,
        t10y2y_t1: Optional[float] = None,
        equity_curve: Optional[Sequence[float]] = None,
        min_order_usd: float = 0.0,
        allow_scale_down: bool = True,
        default_asset_vol: float = 0.22,
    ) -> Dict[str, Any]:
        """
        Unified portfolio-level pre-trade risk gate enforcing:
        1. Drawdown circuit breaker (1-day loss & peak-to-trough trailing DD)
        2. Strictly t-1 lagged macro regime exposure throttle (VIXCLS & T10Y2Y)
        3. Single-name and GICS sector exposure caps
        4. Portfolio gross and net exposure caps
        5. Portfolio volatility targeting (with optional asset correlation matrix)
        """
        sym = str(symbol or "").strip().upper()
        clean_side = str(side or "BUY").strip().upper()
        eq = _clean_float(equity_usd, 0.0)
        px = _clean_float(entry_price, 0.0)
        prop_notional = max(0.0, _clean_float(proposed_notional_usd, 0.0))

        macro = macro_snapshot if isinstance(macro_snapshot, Mapping) else {}
        eff_vix = _clean_optional_float(
            vix_t1 if vix_t1 is not None else (macro.get("vix_t1") if "vix_t1" in macro else macro.get("VIXCLS", macro.get("vix")))
        )
        eff_curve = _clean_optional_float(
            t10y2y_t1 if t10y2y_t1 is not None else (macro.get("t10y2y_t1") if "t10y2y_t1" in macro else macro.get("T10Y2Y", macro.get("t10y2y")))
        )
        macro_throttle = self.compute_macro_throttle(vix_t1=eff_vix, t10y2y_t1=eff_curve)
        cb_res = self.evaluate_drawdown_circuit_breaker(equity_curve or [])

        eff_target_vol = float(self.config.target_ann_vol)
        base_net_cap = float(
            self.config.max_net_exposure
            if self.config.max_net_exposure is not None
            else self.config.max_leverage
        )
        cb_scale = float(cb_res.get("target_exposure_scale", 1.0))
        eff_gross_cap = float(self.config.max_leverage) * macro_throttle * cb_scale
        eff_net_cap = base_net_cap * macro_throttle * cb_scale

        def _reject(
            rule: str,
            reason: str,
            *,
            curr_gross: float = 0.0,
            proj_gross: float = 0.0,
            curr_net: float = 0.0,
            proj_net: float = 0.0,
            exist_vol: float = 0.0,
            proj_vol: float = 0.0,
        ) -> Dict[str, Any]:
            return {
                "allowed": False,
                "scaled": False,
                "scale_reasons": [],
                "rule": rule,
                "rejection_reason": reason,
                "approved_shares": 0,
                "approved_notional_usd": 0.0,
                "proposed_notional_usd": round(prop_notional, 2),
                "macro_throttle": macro_throttle,
                "macro_as_of": str(macro.get("as_of") or macro.get("date") or ""),
                "vix_t1": eff_vix,
                "t10y2y_t1": eff_curve,
                "drawdown_circuit_breaker": cb_res,
                "current_gross_exposure": round(curr_gross, 4),
                "projected_gross_exposure": round(proj_gross, 4),
                "effective_gross_cap": round(eff_gross_cap, 4),
                "current_net_exposure": round(curr_net, 4),
                "projected_net_exposure": round(proj_net, 4),
                "effective_net_cap": round(eff_net_cap, 4),
                "existing_portfolio_vol": round(exist_vol, 4),
                "projected_portfolio_vol": round(proj_vol, 4),
                "target_ann_vol": round(eff_target_vol, 4),
                "vol_targeted_weights": {},
            }

        if not sym or eq <= 0.0 or px <= 0.0 or prop_notional <= 0.0:
            return _reject("PORTFOLIO_INVALID_ORDER", "Invalid symbol, equity, price, or order notional.")

        existing_weights: Dict[str, float] = {}
        if isinstance(current_weights, Mapping):
            for k, v in current_weights.items():
                sk = str(k).strip().upper()
                wv = _clean_float(v, 0.0)
                if sk and abs(wv) > 1e-12:
                    existing_weights[sk] = existing_weights.get(sk, 0.0) + wv
        else:
            for pos in positions or ():
                if not isinstance(pos, Mapping):
                    continue
                p_sym = str(pos.get("symbol") or "").strip().upper()
                if not p_sym:
                    continue
                p_side = str(pos.get("side") or "BUY").strip().upper()
                qty = abs(_clean_float(pos.get("quantity", pos.get("qty")), 0.0))
                p_px = _clean_float(pos.get("current_price"), 0.0) or _clean_float(pos.get("entry_price"), 0.0)
                mult = _clean_float(pos.get("multiplier"), 1.0) or 1.0
                notional = qty * p_px * mult
                if notional <= 0.0:
                    notional = abs(_clean_float(pos.get("market_value"), 0.0))
                if notional <= 0.0:
                    continue
                signed = -notional if p_side == "SELL" else notional
                existing_weights[p_sym] = existing_weights.get(p_sym, 0.0) + (signed / eq)

        current_gross = sum(abs(v) for v in existing_weights.values())
        current_net = sum(existing_weights.values())

        vols: Dict[str, float] = {}
        fallback_v = max(0.01, _clean_float(default_asset_vol, 0.22))
        if isinstance(asset_vols, Mapping):
            for k, v in asset_vols.items():
                fv = _clean_float(v, 0.0)
                if fv > 0.0:
                    vols[str(k).strip().upper()] = fv
        for k in existing_weights:
            if k not in vols:
                vols[k] = fallback_v
        cand_v = _clean_optional_float(candidate_ann_vol)
        if cand_v is not None and cand_v > 0.0:
            vols[sym] = cand_v
        elif sym not in vols:
            vols[sym] = fallback_v

        exist_vol = self._compute_portfolio_vol(existing_weights, vols, corr_matrix=corr_matrix)

        if cb_res.get("triggered"):
            return _reject(
                "PORTFOLIO_DRAWDOWN_CIRCUIT_BREAKER",
                f"Portfolio drawdown circuit breaker active: {cb_res.get('reason')}",
                curr_gross=current_gross,
                proj_gross=current_gross,
                curr_net=current_net,
                proj_net=current_net,
                exist_vol=exist_vol,
                proj_vol=exist_vol,
            )

        direction = -1.0 if clean_side == "SELL" else 1.0
        w_exist_sym = existing_weights.get(sym, 0.0)
        cand_weight_abs = (prop_notional / eq) * macro_throttle
        scale_reasons: List[str] = []
        limiting_rule = "OK"

        if macro_throttle < 1.0 - 1e-9:
            scale_reasons.append(f"t-1 macro throttle {macro_throttle:.3f}x")
            limiting_rule = "PORTFOLIO_MACRO_THROTTLE"

        # 1. Single-name exposure cap (from PortfolioRiskConfig.max_single_weight)
        projected_sym_w = w_exist_sym + direction * cand_weight_abs
        if abs(projected_sym_w) > abs(w_exist_sym) + 1e-9 and abs(projected_sym_w) > self.config.max_single_weight + 1e-9:
            single_headroom = max(0.0, self.config.max_single_weight - abs(w_exist_sym))
            if (not allow_scale_down) or single_headroom <= 1e-9:
                return _reject(
                    "PORTFOLIO_SINGLE_NAME_CAP",
                    f"{sym} projected weight {abs(projected_sym_w):.2%} exceeds {self.config.max_single_weight:.2%} single-name cap.",
                    curr_gross=current_gross,
                    proj_gross=current_gross - abs(w_exist_sym) + abs(projected_sym_w),
                    curr_net=current_net,
                    proj_net=current_net + direction * cand_weight_abs,
                    exist_vol=exist_vol,
                    proj_vol=exist_vol,
                )
            cand_weight_abs = min(cand_weight_abs, single_headroom)
            scale_reasons.append(f"single-name cap {self.config.max_single_weight:.1%}")
            limiting_rule = "PORTFOLIO_SINGLE_NAME_CAP"

        # 2. GICS sector gross exposure cap (aligned with PortfolioRiskEngine.apply_exposure_caps)
        sym_sec = get_gics_sector(sym, custom_sector_map=sector_map)
        other_sec_gross = sum(
            abs(w)
            for k, w in existing_weights.items()
            if k != sym and get_gics_sector(k, custom_sector_map=sector_map) == sym_sec
        )
        curr_sec_gross = other_sec_gross + abs(w_exist_sym)
        proj_sec_gross = other_sec_gross + abs(w_exist_sym + direction * cand_weight_abs)
        if proj_sec_gross > curr_sec_gross + 1e-9 and proj_sec_gross > self.config.max_sector_weight + 1e-9:
            sec_headroom = max(0.0, self.config.max_sector_weight - curr_sec_gross)
            if (not allow_scale_down) or sec_headroom <= 1e-9:
                return _reject(
                    "PORTFOLIO_SECTOR_CAP",
                    f"{sym_sec} projected gross exposure {proj_sec_gross:.2%} exceeds {self.config.max_sector_weight:.2%} cap.",
                    curr_gross=current_gross,
                    proj_gross=current_gross - abs(w_exist_sym) + abs(w_exist_sym + direction * cand_weight_abs),
                    curr_net=current_net,
                    proj_net=current_net + direction * cand_weight_abs,
                    exist_vol=exist_vol,
                    proj_vol=exist_vol,
                )
            cand_weight_abs = min(cand_weight_abs, sec_headroom)
            scale_reasons.append(f"{sym_sec} sector cap {self.config.max_sector_weight:.1%}")
            limiting_rule = "PORTFOLIO_SECTOR_CAP"

        # 3. Portfolio gross exposure cap (max_leverage * macro_throttle)
        proj_gross = current_gross - abs(w_exist_sym) + abs(w_exist_sym + direction * cand_weight_abs)
        if proj_gross > current_gross + 1e-9 and proj_gross > eff_gross_cap + 1e-9:
            gross_headroom = max(0.0, eff_gross_cap - current_gross) if (w_exist_sym * direction >= 0.0) else max(
                0.0, eff_gross_cap - (current_gross - abs(w_exist_sym))
            )
            if (not allow_scale_down) or gross_headroom <= 1e-9:
                return _reject(
                    "PORTFOLIO_GROSS_EXPOSURE_CAP",
                    f"Projected gross exposure {proj_gross:.3f}x exceeds effective cap {eff_gross_cap:.3f}x (macro_throttle={macro_throttle:.3f}).",
                    curr_gross=current_gross,
                    proj_gross=proj_gross,
                    curr_net=current_net,
                    proj_net=current_net + direction * cand_weight_abs,
                    exist_vol=exist_vol,
                    proj_vol=exist_vol,
                )
            cand_weight_abs = min(cand_weight_abs, gross_headroom)
            scale_reasons.append(f"gross cap {eff_gross_cap:.2f}x")
            limiting_rule = "PORTFOLIO_GROSS_EXPOSURE_CAP"

        # 4. Portfolio net exposure cap (max_net_exposure * macro_throttle)
        proj_net = current_net + direction * cand_weight_abs
        if abs(proj_net) > abs(current_net) + 1e-9 and abs(proj_net) > eff_net_cap + 1e-9:
            net_headroom = max(0.0, eff_net_cap - current_net) if direction > 0.0 else max(0.0, eff_net_cap + current_net)
            if (not allow_scale_down) or net_headroom <= 1e-9:
                return _reject(
                    "PORTFOLIO_NET_EXPOSURE_CAP",
                    f"Projected net exposure {proj_net:+.3f}x exceeds effective cap ±{eff_net_cap:.3f}x (macro_throttle={macro_throttle:.3f}).",
                    curr_gross=current_gross,
                    proj_gross=current_gross - abs(w_exist_sym) + abs(w_exist_sym + direction * cand_weight_abs),
                    curr_net=current_net,
                    proj_net=proj_net,
                    exist_vol=exist_vol,
                    proj_vol=exist_vol,
                )
            cand_weight_abs = min(cand_weight_abs, net_headroom)
            scale_reasons.append(f"net cap ±{eff_net_cap:.2f}x")
            limiting_rule = "PORTFOLIO_NET_EXPOSURE_CAP"

        # 5. Portfolio volatility target (apply_volatility_target upper-bound enforcement)
        trial_weights = dict(existing_weights)
        trial_weights[sym] = w_exist_sym + direction * cand_weight_abs
        post_vol = self._compute_portfolio_vol(trial_weights, vols, corr_matrix=corr_matrix)
        vol_targeted = self.apply_volatility_target(
            trial_weights,
            vols,
            target_ann_vol=eff_target_vol,
            max_leverage=eff_gross_cap if eff_gross_cap > 0.0 else self.config.max_leverage,
            corr_matrix=corr_matrix,
        )

        if post_vol > eff_target_vol + 1e-9 and post_vol > exist_vol + 1e-9:
            if exist_vol >= eff_target_vol - 1e-9:
                return _reject(
                    "PORTFOLIO_VOLATILITY_TARGET",
                    f"Portfolio vol {exist_vol:.2%} already at/above target {eff_target_vol:.2%}; {sym} raises vol to {post_vol:.2%}.",
                    curr_gross=current_gross,
                    proj_gross=current_gross - abs(w_exist_sym) + abs(trial_weights[sym]),
                    curr_net=current_net,
                    proj_net=current_net + direction * cand_weight_abs,
                    exist_vol=exist_vol,
                    proj_vol=post_vol,
                )
            if not allow_scale_down:
                return _reject(
                    "PORTFOLIO_VOLATILITY_TARGET",
                    f"Projected portfolio vol {post_vol:.2%} exceeds target {eff_target_vol:.2%}.",
                    curr_gross=current_gross,
                    proj_gross=current_gross - abs(w_exist_sym) + abs(trial_weights[sym]),
                    curr_net=current_net,
                    proj_net=current_net + direction * cand_weight_abs,
                    exist_vol=exist_vol,
                    proj_vol=post_vol,
                )

            lo_a, hi_a = 0.0, 1.0
            for _ in range(32):
                mid_a = 0.5 * (lo_a + hi_a)
                w_test = dict(existing_weights)
                w_test[sym] = w_exist_sym + direction * (cand_weight_abs * mid_a)
                if self._compute_portfolio_vol(w_test, vols, corr_matrix=corr_matrix) <= eff_target_vol:
                    lo_a = mid_a
                else:
                    hi_a = mid_a
            cand_weight_abs = cand_weight_abs * lo_a
            if cand_weight_abs <= 1e-9:
                return _reject(
                    "PORTFOLIO_VOLATILITY_TARGET",
                    f"Projected portfolio vol {post_vol:.2%} leaves zero headroom under {eff_target_vol:.2%} target.",
                    curr_gross=current_gross,
                    proj_gross=current_gross,
                    curr_net=current_net,
                    proj_net=current_net,
                    exist_vol=exist_vol,
                    proj_vol=post_vol,
                )
            scale_reasons.append(f"vol target {eff_target_vol:.1%}")
            limiting_rule = "PORTFOLIO_VOLATILITY_TARGET"

        approved_notional = cand_weight_abs * eq
        approved_shares = int(math.floor(approved_notional / px))
        final_notional = round(approved_shares * px, 2)
        final_w_delta = (final_notional / eq) if approved_shares > 0 else 0.0
        final_weights = dict(existing_weights)
        final_weights[sym] = w_exist_sym + direction * final_w_delta
        final_gross = sum(abs(v) for v in final_weights.values())
        final_net = sum(final_weights.values())
        final_vol = self._compute_portfolio_vol(final_weights, vols, corr_matrix=corr_matrix)

        if approved_shares < 1 or (float(min_order_usd or 0.0) > 0.0 and final_notional < float(min_order_usd)):
            fail_rule = limiting_rule if limiting_rule != "OK" else "PORTFOLIO_RISK_CAP"
            return _reject(
                fail_rule,
                (
                    f"{sym} post-gate size ${final_notional:,.2f} ({approved_shares} sh) below minimum "
                    f"${float(min_order_usd):,.2f} after {', '.join(scale_reasons) or 'portfolio risk caps'}."
                ),
                curr_gross=current_gross,
                proj_gross=final_gross,
                curr_net=current_net,
                proj_net=final_net,
                exist_vol=exist_vol,
                proj_vol=final_vol,
            )

        return {
            "allowed": True,
            "scaled": bool(scale_reasons),
            "scale_reasons": scale_reasons,
            "rule": limiting_rule if scale_reasons else "OK",
            "rejection_reason": None,
            "approved_shares": approved_shares,
            "approved_notional_usd": final_notional,
            "proposed_notional_usd": round(prop_notional, 2),
            "macro_throttle": macro_throttle,
            "macro_as_of": str(macro.get("as_of") or macro.get("date") or ""),
            "vix_t1": eff_vix,
            "t10y2y_t1": eff_curve,
            "drawdown_circuit_breaker": cb_res,
            "current_gross_exposure": round(current_gross, 4),
            "projected_gross_exposure": round(final_gross, 4),
            "effective_gross_cap": round(eff_gross_cap, 4),
            "current_net_exposure": round(current_net, 4),
            "projected_net_exposure": round(final_net, 4),
            "effective_net_cap": round(eff_net_cap, 4),
            "existing_portfolio_vol": round(exist_vol, 4),
            "projected_portfolio_vol": round(final_vol, 4),
            "target_ann_vol": round(eff_target_vol, 4),
            "vol_targeted_weights": vol_targeted,
        }


def load_t1_macro_snapshot(
    macro_parquet_path: Union[str, Path],
    as_of_date: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    """
    Read strictly t-1 lagged VIXCLS and T10Y2Y from `macro_daily.parquet` in read-only mode.
    Slices strictly before `t` BEFORE forward-filling so current/future rows never leak into t-1.
    """
    path = Path(macro_parquet_path)
    if not path.is_file():
        return None
    try:
        import pandas as pd

        df = pd.read_parquet(path)
        if df is None or df.empty:
            return None
        if "date" in df.columns:
            df = df.copy()
            df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.tz_localize(None).dt.normalize()
            df = df.dropna(subset=["date"]).sort_values("date")
            if df.empty:
                return None

        if as_of_date is not None and "date" in df.columns:
            cutoff = pd.Timestamp(as_of_date)
            if cutoff.tzinfo is not None:
                cutoff = cutoff.tz_localize(None)
            cutoff = cutoff.normalize()
            past_df = df[df["date"] < cutoff]
            if past_df.empty:
                return None
            lag_df = past_df
        else:
            # Drop the latest (t) row before forward-filling when >= 2 rows exist (matches DeskBridge).
            lag_df = df.iloc[:-1] if len(df) >= 2 else df

        as_of_raw = lag_df["date"].iloc[-1] if "date" in lag_df.columns else ""
        as_of = as_of_raw.strftime("%Y-%m-%d") if hasattr(as_of_raw, "strftime") else str(as_of_raw)[:10]

        def _t1_val(col: str) -> Optional[float]:
            if col not in lag_df.columns:
                return None
            series = pd.to_numeric(lag_df[col], errors="coerce").ffill()
            val = series.iloc[-1]
            if pd.isna(val):
                return None
            num = _clean_optional_float(val)
            return round(num, 4) if num is not None else None

        return {
            "as_of": as_of,
            "vix_t1": _t1_val("VIXCLS"),
            "t10y2y_t1": _t1_val("T10Y2Y"),
            "lag_mode": "t-1",
        }
    except Exception:
        return None


def build_risk_telemetry(
    desk_state: Dict[str, Any],
    macro_snapshot: Optional[Dict[str, Any]] = None,
    *,
    config: Optional[PortfolioRiskConfig] = None,
) -> Dict[str, Any]:
    """
    Compute portfolio-level risk telemetry from read-only desk state and t-1 macro snapshot.
    Never mutates inputs or external state.
    """
    cfg = config or PortfolioRiskConfig()
    engine = PortfolioRiskEngine(cfg)

    state = desk_state if isinstance(desk_state, Mapping) else {}
    equity = _clean_float(state.get("equity"), 0.0)
    cash = _clean_float(state.get("cash"), 0.0)
    initial_cash = _clean_float(state.get("initial_cash"), 0.0)
    positions = state.get("positions") if isinstance(state.get("positions"), list) else []

    signed_notionals: Dict[str, float] = {}
    sector_gross: Dict[str, float] = {}
    gross_notional = 0.0
    net_notional = 0.0

    for pos in positions:
        if not isinstance(pos, Mapping):
            continue
        sym = str(pos.get("symbol") or "").strip().upper()
        if not sym:
            continue
        side = str(pos.get("side") or "BUY").strip().upper()
        qty = abs(_clean_float(pos.get("qty", pos.get("quantity")), 0.0))
        px = _clean_float(pos.get("current_price"), 0.0) or _clean_float(pos.get("entry_price"), 0.0)
        mult = _clean_float(pos.get("multiplier"), 1.0) or 1.0
        notional = qty * px * mult
        if notional <= 0.0:
            continue
        signed = -notional if side == "SELL" else notional
        signed_notionals[sym] = signed_notionals.get(sym, 0.0) + signed
        gross_notional += notional
        net_notional += signed

        sec = get_gics_sector(sym)
        sector_gross[sec] = sector_gross.get(sec, 0.0) + notional

    denom = equity if equity > 0.0 else 0.0
    weights = {sym: (val / denom) for sym, val in signed_notionals.items()} if denom > 0.0 else {}
    sector_exposures = (
        {sec: round(val / denom, 4) for sec, val in sorted(sector_gross.items())}
        if denom > 0.0
        else {}
    )

    abs_weights = [abs(w) for w in weights.values()]
    max_single_weight = round(max(abs_weights, default=0.0), 4)
    max_sector_weight = round(max(sector_exposures.values(), default=0.0), 4)
    top_sector = max(sector_exposures, key=lambda k: sector_exposures[k]) if sector_exposures else None
    hhi = round(sum(w * w for w in abs_weights), 4)

    breaches: List[Dict[str, Any]] = []
    for sym, w in sorted(weights.items()):
        if abs(w) > cfg.max_single_weight + 1e-6:
            breaches.append(
                {
                    "type": "SINGLE_NAME_CAP",
                    "target": sym,
                    "weight": round(abs(w), 4),
                    "limit": cfg.max_single_weight,
                }
            )
    for sec, sec_w in sorted(sector_exposures.items()):
        if sec_w > cfg.max_sector_weight + 1e-6:
            breaches.append(
                {
                    "type": "SECTOR_CAP",
                    "target": sec,
                    "weight": sec_w,
                    "limit": cfg.max_sector_weight,
                }
            )

    macro = macro_snapshot if isinstance(macro_snapshot, Mapping) else {}
    vix_t1 = _clean_optional_float(
        macro.get("vix_t1") if "vix_t1" in macro else macro.get("VIXCLS", macro.get("vix"))
    )
    t10y2y_t1 = _clean_optional_float(
        macro.get("t10y2y_t1") if "t10y2y_t1" in macro else macro.get("T10Y2Y", macro.get("t10y2y"))
    )
    macro_throttle = engine.compute_macro_throttle(vix_t1=vix_t1, t10y2y_t1=t10y2y_t1)

    explicit_curve = state.get("equity_curve")
    if isinstance(explicit_curve, AbcSequence) and not isinstance(explicit_curve, (str, bytes)) and len(explicit_curve) >= 2:
        cb_result = engine.evaluate_drawdown_circuit_breaker(explicit_curve)
    elif equity > 0.0:
        peak_eq = max(equity, initial_cash) if initial_cash > 0.0 else equity
        cb_result = engine.evaluate_drawdown_circuit_breaker(
            [peak_eq, equity],
            daily_loss_limit=-1.0,
            max_trailing_dd=cfg.max_trailing_dd,
        )
    else:
        cb_result = engine.evaluate_drawdown_circuit_breaker([])

    gross_exposure = round(gross_notional / denom, 4) if denom > 0.0 else 0.0
    net_exposure = round(net_notional / denom, 4) if denom > 0.0 else 0.0
    cash_pct = round(cash / denom, 4) if denom > 0.0 else 0.0

    effective_exposure_cap = round(
        min(cfg.max_leverage, macro_throttle * float(cb_result["target_exposure_scale"])),
        4,
    )

    return {
        "lag_mode": "t-1",
        "macro_available": bool(vix_t1 is not None or t10y2y_t1 is not None),
        "macro_as_of": str(macro.get("as_of") or macro.get("date") or ""),
        "vix_t1": vix_t1,
        "t10y2y_t1": t10y2y_t1,
        "macro_throttle": macro_throttle,
        "effective_exposure_cap": effective_exposure_cap,
        "drawdown_circuit_breaker": cb_result,
        "gross_exposure": gross_exposure,
        "net_exposure": net_exposure,
        "gross_notional": round(gross_notional, 2),
        "net_notional": round(net_notional, 2),
        "cash_pct": cash_pct,
        "concentration": {
            "position_count": len(weights),
            "max_single_weight": max_single_weight,
            "max_sector_weight": max_sector_weight,
            "top_sector": top_sector,
            "hhi": hhi,
            "sector_exposures": sector_exposures,
            "breaches": breaches,
        },
        "config": {
            "target_ann_vol": cfg.target_ann_vol,
            "max_leverage": cfg.max_leverage,
            "max_net_exposure": cfg.max_net_exposure if cfg.max_net_exposure is not None else cfg.max_leverage,
            "max_single_weight": cfg.max_single_weight,
            "max_sector_weight": cfg.max_sector_weight,
            "min_beta": cfg.min_beta,
            "max_beta": cfg.max_beta,
            "daily_loss_limit": cfg.daily_loss_limit,
            "max_trailing_dd": cfg.max_trailing_dd,
        },
    }
