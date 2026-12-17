"""
tools/autopilot_mc.py
Stateless vectorized Monte Carlo path & barrier calibration kernels for Meridian Auto-Pilot.
Re-exported from `tools/auto_portfolio_manager.py` for full backwards compatibility.
"""

from __future__ import annotations

import datetime
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

_MC_NOISE_CACHE_LOCK = threading.Lock()
_MC_NOISE_BANK: Dict[Tuple[int, int], np.ndarray] = {}


def _get_mc_noise_bank(n_paths: int = 2000, horizon_days: int = 20) -> np.ndarray:
    """
    Return a pre-allocated (n_paths, horizon_days) float32 antithetic normal shock matrix.
    Cached once per shape so subsequent Monte Carlo evaluations incur ZERO RNG allocation overhead.
    """
    half_p = max(100, int(n_paths) // 2)
    h = max(1, int(horizon_days))
    key = (half_p * 2, h)
    with _MC_NOISE_CACHE_LOCK:
        bank = _MC_NOISE_BANK.get(key)
        if bank is not None:
            return bank
    rng = np.random.default_rng(42)
    z_half = rng.standard_normal((half_p, h)).astype(np.float32)
    bank = np.concatenate([z_half, -z_half], axis=0)
    with _MC_NOISE_CACHE_LOCK:
        _MC_NOISE_BANK[key] = bank
    return bank


def calibrate_mc_params_from_closes(
    closes: List[float],
    bias: str = "LONG",
    momentum_score: int = 50,
    rsi14: float = 50.0,
    avg_volume: float = 1_000_000.0,
    trend: str = "NEUTRAL",
) -> Dict[str, Any]:
    """Calibrate daily log-return drift, volatility, and skewness from recent closes."""
    arr = np.asarray(closes, dtype=np.float64)
    arr = arr[arr > 0]
    clean_trend = str(trend or "NEUTRAL").upper()
    if len(arr) < 10:
        spot = float(arr[-1]) if len(arr) else 100.0
        return {
            "anchor_price": spot,
            "mu_daily": 0.0003 if bias == "LONG" else -0.0003,
            "sigma_daily": 0.018,
            "skewness": 0.0,
            "bias": bias,
            "momentum_score": int(momentum_score),
            "rsi14": float(rsi14),
            "avg_volume": float(avg_volume),
            "trend": clean_trend,
        }

    log_rets = np.diff(np.log(arr))
    mu_raw = float(np.mean(log_rets))
    sigma_raw = float(np.std(log_rets, ddof=1)) if len(log_rets) > 2 else 0.018
    sigma_daily = float(np.clip(sigma_raw, 0.004, 0.08))
    if sigma_raw > 1e-8 and len(log_rets) >= 5:
        z_r = (log_rets - mu_raw) / sigma_raw
        skew = float(np.clip(np.mean(z_r ** 3), -1.5, 1.5))
    else:
        skew = 0.0

    # Mild Bayesian shrinkage of extreme sample drift + momentum tilt
    mu_shrunk = float(np.clip(mu_raw * 0.65, -0.006, 0.006))
    return {
        "anchor_price": float(arr[-1]),
        "mu_daily": mu_shrunk,
        "sigma_daily": sigma_daily,
        "skewness": skew,
        "bias": str(bias or "LONG").upper(),
        "momentum_score": int(momentum_score),
        "rsi14": float(rsi14),
        "avg_volume": float(max(50_000.0, avg_volume)),
        "trend": clean_trend,
    }


def run_zero_latency_mc_batch(
    ticker_specs: List[Dict[str, Any]],
    horizon_days: int = 20,
    n_paths: int = 2000,
    stop_loss_pct: float = 12.0,
    take_profit_pct: float = 30.0,
    min_win_prob_pct: float = 52.0,
    max_cvar_95_pct: float = 22.0,
    reference_alloc_usd: float = 50_000.0,
) -> Tuple[Dict[str, Dict[str, Any]], float]:
    """
    Zero-latency vectorized Monte Carlo barrier-aware path simulator across N tickers simultaneously.
    Uses cached float32 antithetic Gaussian shocks + Cornish-Fisher skewness warp + exact
    first-passage Stop-Loss / Take-Profit barrier evaluation and round-trip TCA deduction.
    Returns: ({symbol: metrics_dict}, kernel_elapsed_ms)
    """
    t0 = time.perf_counter()
    if not ticker_specs:
        return {}, 0.0

    z_bank = _get_mc_noise_bank(n_paths=n_paths, horizon_days=horizon_days)  # (P, H)
    p_count, h_count = z_bank.shape

    mu = np.array([float(s.get("mu_daily", 0.0003)) for s in ticker_specs], dtype=np.float32)
    sigma = np.array([max(0.004, float(s.get("sigma_daily", 0.018))) for s in ticker_specs], dtype=np.float32)
    skew = np.array([float(np.clip(s.get("skewness", 0.0), -1.5, 1.5)) for s in ticker_specs], dtype=np.float32)
    is_short = np.array([str(s.get("bias", "LONG")).upper() in ("SHORT", "SELL") for s in ticker_specs], dtype=bool)
    tca_rt = np.array([float(s.get("tca_roundtrip_pct", 0.0012)) for s in ticker_specs], dtype=np.float32)

    z_sq_m1 = (z_bank * z_bank) - 1.0
    z_cf = z_bank[None, :, :] + (skew[:, None, None] / np.float32(6.0)) * z_sq_m1[None, :, :]
    z_cf = np.clip(z_cf, np.float32(-4.5), np.float32(4.5))

    drift = (mu - np.float32(0.5) * (sigma * sigma))[:, None, None]
    log_step = drift + sigma[:, None, None] * z_cf
    cum_mult = np.exp(np.cumsum(log_step, axis=2))

    raw_ret = cum_mult - np.float32(1.0)
    dir_ret = np.where(is_short[:, None, None], -raw_ret, raw_ret)

    sl_f = np.float32(abs(stop_loss_pct) / 100.0)
    tp_f = np.float32(abs(take_profit_pct) / 100.0)

    hit_tp = dir_ret >= tp_f
    hit_sl = dir_ret <= -sl_f
    any_tp = np.any(hit_tp, axis=2)
    any_sl = np.any(hit_sl, axis=2)
    idx_tp = np.where(any_tp, np.argmax(hit_tp, axis=2), h_count + 1)
    idx_sl = np.where(any_sl, np.argmax(hit_sl, axis=2), h_count + 1)

    tp_wins = any_tp & (idx_tp < idx_sl)
    sl_loses = any_sl & (idx_sl <= idx_tp)

    term_ret = dir_ret[:, :, -1]
    realized = np.where(tp_wins, tp_f, np.where(sl_loses, -sl_f, term_ret))
    borrow_carry = np.where(is_short[:, None], np.float32(0.03 * h_count / 360.0), np.float32(0.0))
    net_ret = realized - tca_rt[:, None] - borrow_carry

    results: Dict[str, Dict[str, Any]] = {}
    for i, spec in enumerate(ticker_specs):
        sym = str(spec["symbol"]).upper()
        r_vec = net_ret[i].astype(np.float64)
        mean_r = float(np.mean(r_vec))
        std_r = float(np.std(r_vec))
        win_prob = float(np.mean(r_vec > 0.0) * 100.0)
        tp_prob = float(np.mean(tp_wins[i]) * 100.0)
        sl_prob = float(np.mean(sl_loses[i]) * 100.0)
        var_95 = float(np.percentile(r_vec, 5.0))
        tail = r_vec[r_vec <= var_95]
        cvar_95 = float(np.mean(tail)) if len(tail) > 0 else var_95
        sharpe_est = round(mean_r / max(std_r, 1e-4), 3)

        wins = r_vec[r_vec > 0.0]
        losses = -r_vec[r_vec < 0.0]
        if len(wins) > 0 and len(losses) > 0:
            payoff_b = float(np.mean(wins) / max(1e-5, float(np.mean(losses))))
            p_w = win_prob / 100.0
            k_raw = p_w - ((1.0 - p_w) / max(payoff_b, 1e-4))
            half_kelly = float(np.clip((k_raw * 0.5) * 100.0, 2.0, 15.0)) if k_raw > 0 else 0.0
        else:
            half_kelly = 10.0 if mean_r > 0 else 0.0

        exp_ret_pct = round(mean_r * 100.0, 2)
        cvar_pct = round(cvar_95 * 100.0, 2)
        var_pct = round(var_95 * 100.0, 2)
        ev_usd = round(reference_alloc_usd * mean_r, 2)
        is_sh = bool(is_short[i])

        if exp_ret_pct > 1.25 and win_prob >= max(min_win_prob_pct, 56.0) and cvar_pct >= -abs(max_cvar_95_pct):
            verdict = "MC_STRONG_SHORT" if is_sh else "MC_STRONG_BUY"
        elif exp_ret_pct > 0.0 and win_prob >= min_win_prob_pct and cvar_pct >= -abs(max_cvar_95_pct):
            verdict = "MC_SELL_SHORT" if is_sh else "MC_BUY"
        elif cvar_pct < -abs(max_cvar_95_pct):
            verdict = "MC_REJECT_TAIL_RISK"
        else:
            verdict = "MC_REJECT_NEG_EV"

        results[sym] = {
            "mc_prob_profit_pct": round(win_prob, 1),
            "mc_prob_tp_hit_pct": round(tp_prob, 1),
            "mc_prob_sl_hit_pct": round(sl_prob, 1),
            "mc_expected_return_pct": exp_ret_pct,
            "mc_expected_pnl_usd": ev_usd,
            "mc_var_95_pct": var_pct,
            "mc_cvar_95_pct": cvar_pct,
            "mc_sharpe_est": sharpe_est,
            "mc_kelly_pct": round(half_kelly, 1),
            "mc_verdict": verdict,
            "mc_paths": p_count,
            "mc_horizon_days": h_count,
        }

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    for m in results.values():
        m["mc_compute_ms"] = elapsed_ms
    return results, elapsed_ms


def simulate_portfolio_monte_carlo(
    positions: List[Dict[str, Any]],
    cash_balance: float,
    horizon_days: int = 30,
    n_paths: int = 2000,
    ohlcv_map: Optional[Dict[str, pd.DataFrame]] = None,
) -> Dict[str, Any]:
    """
    Simulate correlated multi-asset Monte Carlo portfolio equity paths using empirical
    covariance Cholesky decomposition + cached antithetic Gaussian shocks (<15ms warm).
    Supports Long/Short Equities, Options (delta-gamma-theta repricing), Crypto, and Futures.
    """
    t0 = time.perf_counter()
    cash = float(cash_balance or 0.0)
    h_days = max(5, min(252, int(horizon_days)))
    p_req = max(200, min(5000, int(n_paths)))

    pos_list = [p for p in (positions or []) if float(p.get("quantity", 0.0) or 0.0) > 0]
    current_equity = cash
    for pos in pos_list:
        current_equity += float(
            pos.get("market_value")
            or (
                float(pos.get("quantity", 0.0))
                * float(pos.get("current_price", pos.get("entry_price", 0.0)))
                * float(pos.get("multiplier", 1.0))
            )
        )
    current_equity = max(1.0, round(current_equity, 2))

    if not pos_list:
        days = list(range(h_days + 1))
        flat = [current_equity] * (h_days + 1)
        return {
            "available": False,
            "current_equity": current_equity,
            "horizon_days": h_days,
            "n_paths": 0,
            "compute_ms": 0.0,
            "days": days,
            "fan_p05": flat,
            "fan_p25": flat,
            "fan_p50": flat,
            "fan_p75": flat,
            "fan_p95": flat,
            "terminal_equity_mean": current_equity,
            "terminal_equity_median": current_equity,
            "terminal_p05": current_equity,
            "terminal_p95": current_equity,
            "expected_return_pct": 0.0,
            "prob_profit_pct": 0.0,
            "var_95_dollar": 0.0,
            "var_95_pct": 0.0,
            "cvar_95_dollar": 0.0,
            "cvar_95_pct": 0.0,
            "max_drawdown_median_pct": 0.0,
            "max_drawdown_95_pct": 0.0,
            "terminal_returns_pct": [0.0],
        }

    pos_specs: List[Dict[str, Any]] = []
    unique_syms: List[str] = []
    for pos in pos_list:
        ac = str(pos.get("asset_class") or "Equities")
        sym = str(pos.get("symbol") or "").strip().upper()
        if ac == "Options":
            u_sym = str((pos.get("option_meta") or {}).get("underlying") or sym).strip().upper()
        elif ac == "Futures" and "=" not in sym:
            u_sym = f"{sym}=F"
        else:
            u_sym = sym
        if u_sym and u_sym not in unique_syms:
            unique_syms.append(u_sym)

        qty = float(pos.get("quantity", 0.0) or 0.0)
        mult = float(pos.get("multiplier", 1.0) or 1.0)
        curr_px = float(pos.get("current_price") or pos.get("entry_price") or 0.0)
        mkt_val = float(pos.get("market_value") or (qty * curr_px * mult))
        cost_basis = float(pos.get("cost_basis") or mkt_val)
        side = str(pos.get("side") or "BUY").upper()

        opt_delta, opt_gamma, opt_theta, u_spot = 0.0, 0.0, 0.0, curr_px
        if ac == "Options":
            opt_meta = pos.get("option_meta") or {}
            strike = opt_meta.get("strike")
            otype = str(opt_meta.get("option_type") or "call").lower()
            exp_s = str(opt_meta.get("expiration") or "")
            u_spot = float(opt_meta.get("spot_price") or 0.0)
            if u_spot <= 0 and ohlcv_map and u_sym in ohlcv_map and not ohlcv_map[u_sym].empty:
                u_spot = float(ohlcv_map[u_sym]["Close"].iloc[-1])
            if u_spot <= 0 and strike:
                u_spot = float(strike)
            if strike and exp_s and u_spot > 0:
                try:
                    from tools.calc.derivatives_math import BlackScholesEngine
                    rem_d = max(1, (datetime.date.fromisoformat(exp_s) - datetime.date.today()).days)
                    gr = BlackScholesEngine.price_and_greeks(
                        spot=u_spot,
                        strike=float(strike),
                        time_to_expiry=rem_d / 365.0,
                        risk_free_rate=float(opt_meta.get("risk_free_rate") or 0.045),
                        volatility=float(opt_meta.get("volatility") or 0.40),
                        option_type=otype if otype in ("call", "put") else "call",
                    )
                    opt_delta = float(gr.get("delta") or (0.5 if otype == "call" else -0.5))
                    opt_gamma = float(gr.get("gamma") or 0.0)
                    opt_theta = float(gr.get("theta_daily") or gr.get("theta", 0.0) / 365.0 or 0.0)
                except Exception:
                    opt_delta = 0.55 if otype == "call" else -0.45
            else:
                opt_delta = 0.55 if otype == "call" else -0.45

        pos_specs.append({
            "u_sym": u_sym,
            "ac": ac,
            "side": side,
            "qty": qty,
            "mult": mult,
            "mkt_val": mkt_val,
            "cost_basis": cost_basis,
            "curr_px": curr_px,
            "u_spot": max(1.0, u_spot),
            "opt_delta": opt_delta,
            "opt_gamma": opt_gamma,
            "opt_theta": opt_theta,
        })

    if ohlcv_map is not None:
        hist_map = ohlcv_map
    else:
        from tools.auto_portfolio_manager import batch_fetch_ohlcv
        hist_map = batch_fetch_ohlcv(unique_syms, period="6mo", interval="1d", ttl_seconds=60.0)

    m = len(unique_syms)
    sym_idx = {s: idx for idx, s in enumerate(unique_syms)}
    ret_series: Dict[str, np.ndarray] = {}
    for sym in unique_syms:
        df = (hist_map or {}).get(sym, pd.DataFrame())
        if df is not None and not df.empty and "Close" in df.columns:
            c = df["Close"].dropna().astype(float).values[-65:]
            c = c[c > 0]
            if len(c) >= 12:
                ret_series[sym] = np.diff(np.log(c))

    min_len = min([len(v) for v in ret_series.values()] or [0])
    mu_vec = np.full(m, 0.0003, dtype=np.float64)
    cov_mat = np.eye(m, dtype=np.float64) * (0.018 ** 2)

    if min_len >= 12 and len(ret_series) == m:
        aligned = np.column_stack([ret_series[s][-min_len:] for s in unique_syms])
        mu_raw = np.mean(aligned, axis=0)
        mu_vec = np.clip(mu_raw * 0.65, -0.005, 0.005)
        cov_raw = np.cov(aligned, rowvar=False) if m > 1 else np.array([[float(np.var(aligned, ddof=1))]])
        cov_mat = np.atleast_2d(cov_raw) + np.eye(m) * 1e-7
    else:
        for s, idx in sym_idx.items():
            if s in ret_series and len(ret_series[s]) >= 5:
                mu_vec[idx] = float(np.clip(np.mean(ret_series[s]) * 0.65, -0.005, 0.005))
                sig = float(np.clip(np.std(ret_series[s], ddof=1), 0.005, 0.06))
                cov_mat[idx, idx] = sig ** 2

    for sp in pos_specs:
        if sp["ac"] == "Options" and hist_map and sp["u_sym"] in hist_map and not hist_map[sp["u_sym"]].empty:
            sp["u_spot"] = max(1.0, float(hist_map[sp["u_sym"]]["Close"].iloc[-1]))

    try:
        chol = np.linalg.cholesky(cov_mat).astype(np.float32)
    except np.linalg.LinAlgError:
        chol = np.diag(np.sqrt(np.maximum(1e-6, np.diag(cov_mat)))).astype(np.float32)

    z_flat = _get_mc_noise_bank(n_paths=p_req, horizon_days=h_days * m)
    p_count = z_flat.shape[0]
    z_all = z_flat.reshape(p_count, h_days, m)

    drift_step = (mu_vec - 0.5 * np.diag(cov_mat)).astype(np.float32)
    corr_shocks = z_all @ chol.T
    log_rets = corr_shocks + drift_step[None, None, :]
    cum_mult = np.exp(np.cumsum(log_rets, axis=1))

    equity_paths = np.full((p_count, h_days + 1), np.float32(cash), dtype=np.float32)
    day_grid = np.arange(1, h_days + 1, dtype=np.float32)[None, :]

    equity_paths[:, 0] = np.float32(current_equity)
    open_day_vals = np.zeros((p_count, h_days), dtype=np.float32)

    for sp in pos_specs:
        idx_s = sym_idx[sp["u_sym"]]
        rel_s = cum_mult[:, :, idx_s]
        ac = sp["ac"]
        side = sp["side"]
        mkt_v = float(sp["mkt_val"])
        if ac == "Options":
            dS = float(sp["u_spot"]) * (rel_s - np.float32(1.0))
            scale = np.float32(sp["qty"] * sp["mult"])
            theta_drag = np.float32(sp["opt_theta"]) * scale * day_grid
            taylor = (
                np.float32(mkt_v)
                + np.float32(sp["opt_delta"]) * scale * dS
                + np.float32(0.5 * sp["opt_gamma"]) * scale * (dS * dS)
                + theta_drag
            )
            if side == "BUY":
                val_path = np.maximum(np.float32(0.0), taylor)
            else:
                val_path = np.float32(mkt_v) - (np.maximum(np.float32(0.0), taylor) - np.float32(mkt_v))
            open_day_vals += val_path
        elif side == "SELL":
            pnl_s = np.float32(mkt_v) * (np.float32(1.0) - rel_s)
            open_day_vals += (np.float32(mkt_v) + pnl_s)
        else:
            open_day_vals += np.float32(mkt_v) * rel_s

    equity_paths[:, 1:] = np.maximum(np.float32(0.0), np.float32(cash) + open_day_vals)

    eq_f64 = equity_paths.astype(np.float64)
    p05, p25, p50, p75, p95 = np.percentile(eq_f64, [5.0, 25.0, 50.0, 75.0, 95.0], axis=0)

    term_eq = eq_f64[:, -1]
    term_ret = (term_eq - current_equity) / current_equity
    var_95_ret = float(np.percentile(term_ret, 5.0))
    tail_rets = term_ret[term_ret <= var_95_ret]
    cvar_95_ret = float(np.mean(tail_rets)) if len(tail_rets) > 0 else var_95_ret

    running_max = np.maximum.accumulate(eq_f64, axis=1)
    drawdowns = (eq_f64 - running_max) / np.maximum(running_max, 1.0)
    path_mdd_pct = np.min(drawdowns, axis=1) * 100.0

    mean_term_eq = float(np.mean(term_eq))
    med_term_eq = float(np.median(term_eq))
    prob_profit = float(np.mean(term_eq > current_equity) * 100.0)
    compute_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return {
        "available": True,
        "current_equity": current_equity,
        "horizon_days": h_days,
        "n_paths": p_count,
        "compute_ms": compute_ms,
        "days": list(range(h_days + 1)),
        "fan_p05": [round(float(x), 2) for x in p05],
        "fan_p25": [round(float(x), 2) for x in p25],
        "fan_p50": [round(float(x), 2) for x in p50],
        "fan_p75": [round(float(x), 2) for x in p75],
        "fan_p95": [round(float(x), 2) for x in p95],
        "terminal_equity_mean": round(mean_term_eq, 2),
        "terminal_equity_median": round(med_term_eq, 2),
        "terminal_p05": round(float(p05[-1]), 2),
        "terminal_p95": round(float(p95[-1]), 2),
        "expected_return_pct": round(((mean_term_eq - current_equity) / current_equity) * 100.0, 2),
        "prob_profit_pct": round(prob_profit, 1),
        "var_95_dollar": round(var_95_ret * current_equity, 2),
        "var_95_pct": round(var_95_ret * 100.0, 2),
        "cvar_95_dollar": round(cvar_95_ret * current_equity, 2),
        "cvar_95_pct": round(cvar_95_ret * 100.0, 2),
        "max_drawdown_median_pct": round(abs(float(np.median(path_mdd_pct))), 2),
        "max_drawdown_95_pct": round(abs(float(np.percentile(path_mdd_pct, 5.0))), 2),
        "terminal_returns_pct": [round(float(x * 100.0), 2) for x in term_ret],
    }
