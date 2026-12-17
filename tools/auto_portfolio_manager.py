"""
tools/auto_portfolio_manager.py
Low-latency Automated Portfolio Manager & Live Chart Signal Monitor.

Integrates active portfolio automation directly into the Meridian Terminal:
1. Batched multi-ticker OHLCV fetching with short TTL memory cache (<1s refresh).
2. Technical chart monitoring for every invested position (EMA 9/21, Bollinger Bands,
   RSI-14, MACD, ATR, VWAP, Support/Resistance, High-Water Mark trailing stops).
3. Potential Gain & Loss evaluation (Hard Stop, Trailing Profit Lock, Overbought Exit,
   Take-Profit Target, Options Theta Cliff, and Chart Breakdown Alerts).
4. Fast batched AlgoOpportunityScanner deployment into APPROVED high-expectancy setups.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
_BARE_POS_KEY_RE = re.compile(r"^POS_\d+$")

import numpy as np
import pandas as pd
import yfinance as yf

from tools.ai_portfolio_committee import DEFAULT_AI_CACHE_PATH, AIPortfolioCommittee
from tools.alpaca_stream import get_alpaca_stream
from tools.broker_client import AlpacaBrokerClient
from tools.calc.walk_forward_backtest import AlgoOpportunityScanner
from tools.day_trader_skill import DayTraderSkillBridge
from tools.desk_config import DEFAULT_DESK_V2_CONFIG_PATH, DeskV2Config, load_desk_v2_config
from tools.gs_quant_bridge import GsQuantBridge
from tools.paper_trading import PORTFOLIO_FILE, FileLock, PaperTradingEngine, get_paper_trading_engine
from tools.risk_budget import (
    DEFAULT_BLOCKED_TRADES_LOG_PATH,
    RiskBudgetEngine,
    compute_atr_exit_bands,
    evaluate_daily_circuit_breakers,
    is_eod_entry_cutoff_active,
    record_blocked_trade,
)
from tools.sleeve_tracker import DEFAULT_SHADOW_TRADES_LOG_PATH, ShadowSleeveEngine

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_CONFIG_PATH = os.path.join(PROJECT_DIR, "journal", "auto_pilot_config.json")
DEFAULT_STATE_PATH = os.path.join(PROJECT_DIR, "journal", "auto_pilot_state.json")
DEFAULT_LOG_PATH = os.path.join(PROJECT_DIR, "journal", "auto_pilot_log.jsonl")
DEFAULT_DAEMON_STATUS_PATH = os.path.join(PROJECT_DIR, "journal", "fast_daemon_status.json")
DEFAULT_DYNAMIC_WATCHLIST_PATH = os.path.join(PROJECT_DIR, "journal", "dynamic_watchlist.json")
SIDECAR_LOG_PATH = r"C:\Users\HP\.gemini\config\sidecars\us-market-portfolio-manager\management_log.jsonl"

CORE_BENCHMARK_SYMBOLS = {"SPY", "QQQ", "IWM", "GLD", "TLT"}

DEFAULT_LONG_CANDIDATES = [
    # Tech, AI & Semiconductors
    "MU", "NVDA", "APP", "META", "AVGO", "MSFT", "GOOGL", "AMZN", "TSM", "AMD",
    "PLTR", "TSLA", "AAPL", "ARM", "MRVL", "QCOM", "AMAT", "LRCX", "KLAC", "ANET",
    "CRM", "ADBE", "PANW", "CRWD", "NOW", "SNOW", "NFLX",
    # Financials, Payments & Fintech
    "JPM", "GS", "MS", "V", "MA", "BLK", "HOOD", "SOFI", "XLF",
    # Healthcare & Biotech
    "UNH", "LLY", "NVO", "ISRG", "REGN", "VRTX", "XBI", "XLV",
    # Energy, Industrials & Defense
    "XOM", "CVX", "CAT", "GE", "LMT", "RTX", "BA", "XLE", "XLI",
    # Consumer & Mobility
    "COST", "WMT", "HD", "UBER", "ABNB", "SHOP",
    # Broad Index, Sector & Macro ETFs
    "SPY", "QQQ", "IWM", "DIA", "SMH", "XLK", "GLD", "SLV", "TLT", "USO",
]
DEFAULT_SHORT_CANDIDATES = [
    "MRNA", "ORCL", "ENPH", "COIN", "MSTR", "RIVN", "LCID", "PLUG",
    "SNAP", "CHWY", "BYND", "PTON", "AMC", "GME", "CVNA", "UPST",
]
DEFAULT_LEVERAGED_ETF_CANDIDATES = [
    "TQQQ", "SQQQ", "SOXL", "SOXS", "UPRO", "NVDL",
]
DEFAULT_FUTURES_CANDIDATES = [
    "ES=F", "NQ=F", "GC=F", "SI=F", "CL=F",
]

_CACHE_LOCK = threading.Lock()
_CHART_CACHE: Dict[Tuple[str, str, str], Tuple[float, pd.DataFrame]] = {}
_TICKER_POOL: Dict[str, yf.Ticker] = {}
_OPTION_MARK_CACHE: Dict[str, Tuple[float, float]] = {}  # position_id -> (ts, mid_price)
_LAST_SIGNAL_CACHE: Dict[str, Dict[str, Any]] = {}  # symbol -> latest summarize_chart_signal
_SLOW_SCAN_LOCK = threading.Lock()
_CYCLE_LOCK = _SLOW_SCAN_LOCK  # Backwards-compatible alias for slow scans
_STATE_LOCK = threading.Lock()
_DEPLOY_LOCK = threading.Lock()
_MC_NOISE_BANK: Dict[Tuple[int, int], np.ndarray] = {}


def _get_mc_noise_bank(n_paths: int = 2000, horizon_days: int = 20) -> np.ndarray:
    """
    Return a pre-allocated (n_paths, horizon_days) float32 antithetic normal shock matrix.
    Cached once per shape so subsequent Monte Carlo evaluations incur ZERO RNG allocation overhead.
    """
    half_p = max(100, int(n_paths) // 2)
    h = max(1, int(horizon_days))
    key = (half_p * 2, h)
    with _CACHE_LOCK:
        bank = _MC_NOISE_BANK.get(key)
        if bank is not None:
            return bank
    rng = np.random.default_rng(42)
    z_half = rng.standard_normal((half_p, h)).astype(np.float32)
    bank = np.concatenate([z_half, -z_half], axis=0)
    with _CACHE_LOCK:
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
    len(ticker_specs)

    mu = np.array([float(s.get("mu_daily", 0.0003)) for s in ticker_specs], dtype=np.float32)
    sigma = np.array([max(0.004, float(s.get("sigma_daily", 0.018))) for s in ticker_specs], dtype=np.float32)
    skew = np.array([float(np.clip(s.get("skewness", 0.0), -1.5, 1.5)) for s in ticker_specs], dtype=np.float32)
    is_short = np.array([str(s.get("bias", "LONG")).upper() in ("SHORT", "SELL") for s in ticker_specs], dtype=bool)
    tca_rt = np.array([float(s.get("tca_roundtrip_pct", 0.0012)) for s in ticker_specs], dtype=np.float32)

    # Cornish-Fisher skewness adjustment: Z_cf = Z + (skew / 6) * (Z^2 - 1), clipped for stability
    z_sq_m1 = (z_bank * z_bank) - 1.0  # (P, H)
    z_cf = z_bank[None, :, :] + (skew[:, None, None] / np.float32(6.0)) * z_sq_m1[None, :, :]
    z_cf = np.clip(z_cf, np.float32(-4.5), np.float32(4.5))

    # GBM daily log return matrix (N, P, H)
    drift = (mu - np.float32(0.5) * (sigma * sigma))[:, None, None]
    log_step = drift + sigma[:, None, None] * z_cf
    cum_mult = np.exp(np.cumsum(log_step, axis=2))  # (N, P, H)

    # Directional path return matrix (N, P, H)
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
    # Deduct round-trip TCA (and short borrow carry if SHORT)
    borrow_carry = np.where(is_short[:, None], np.float32(0.03 * h_count / 360.0), np.float32(0.0))
    net_ret = realized - tca_rt[:, None] - borrow_carry  # (N, P)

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
        current_equity += float(pos.get("market_value") or (float(pos.get("quantity", 0.0)) * float(pos.get("current_price", pos.get("entry_price", 0.0))) * float(pos.get("multiplier", 1.0))))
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

    # Resolve underlying symbols for every position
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

    hist_map = ohlcv_map if ohlcv_map is not None else batch_fetch_ohlcv(unique_syms, period="6mo", interval="1d", ttl_seconds=60.0)

    # Calibrate correlated returns matrix across unique symbols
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

    # Refresh option underlying spot from fetched history when available
    for sp in pos_specs:
        if sp["ac"] == "Options" and hist_map and sp["u_sym"] in hist_map and not hist_map[sp["u_sym"]].empty:
            sp["u_spot"] = max(1.0, float(hist_map[sp["u_sym"]]["Close"].iloc[-1]))

    try:
        chol = np.linalg.cholesky(cov_mat).astype(np.float32)
    except np.linalg.LinAlgError:
        chol = np.diag(np.sqrt(np.maximum(1e-6, np.diag(cov_mat)))).astype(np.float32)

    z_flat = _get_mc_noise_bank(n_paths=p_req, horizon_days=h_days * m)  # (P, H*M) cached zero-alloc
    p_count = z_flat.shape[0]
    z_all = z_flat.reshape(p_count, h_days, m)  # (P, H, M) antithetic correlated shocks

    # Correlated daily log returns (P, H, M)
    drift_step = (mu_vec - 0.5 * np.diag(cov_mat)).astype(np.float32)
    corr_shocks = z_all @ chol.T
    log_rets = corr_shocks + drift_step[None, None, :]
    cum_mult = np.exp(np.cumsum(log_rets, axis=1))  # (P, H, M) relative to spot=1.0

    # Aggregate equity paths (P, H + 1)
    equity_paths = np.full((p_count, h_days + 1), np.float32(cash), dtype=np.float32)
    day_grid = np.arange(1, h_days + 1, dtype=np.float32)[None, :]  # (1, H)

    # First set day 0 exact current equity across all paths
    equity_paths[:, 0] = np.float32(current_equity)
    open_day_vals = np.zeros((p_count, h_days), dtype=np.float32)

    for sp in pos_specs:
        idx_s = sym_idx[sp["u_sym"]]
        rel_s = cum_mult[:, :, idx_s]  # (P, H)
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
            # Short equity/crypto: cost_basis held as collateral; value = mkt_val - mkt_val*(rel_s - 1)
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

    # Simulated path drawdowns across the horizon
    running_max = np.maximum.accumulate(eq_f64, axis=1)
    drawdowns = (eq_f64 - running_max) / np.maximum(running_max, 1.0)
    path_mdd_pct = np.min(drawdowns, axis=1) * 100.0  # negative values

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


@dataclass
class AutoPilotConfig:
    enabled: bool = False
    refresh_seconds: int = 20
    fast_tick_seconds: int = 2
    slow_scan_seconds: int = 60
    allow_after_hours_paper: bool = False
    auto_deploy_cash: bool = True
    enable_trailing_stop: bool = True
    enable_chart_breakdown_exit: bool = False
    enable_ai_committee_gate: bool = True
    enable_news_discovery: bool = True
    enable_news_due_diligence: bool = True
    news_cache_ttl_minutes: int = 15
    enable_mc_decision_engine: bool = True
    mc_fast_tick_invest: bool = True
    mc_paths: int = 2000
    mc_horizon_days: int = 20
    mc_min_win_prob_pct: float = 52.0
    mc_max_cvar_95_pct: float = 22.0
    allow_short_auto_deploy: bool = False
    mirror_to_alpaca: bool = True
    use_alpaca_bracket_orders: bool = True
    enforce_day_trader_skill: bool = True
    allow_solid_reasoning_bypass: bool = True
    day_trader_max_risk_per_trade_pct: float = 2.0
    day_trader_min_rr: float = 1.5
    equity_stop_loss_pct: float = 12.0
    equity_take_profit_pct: float = 30.0
    trailing_activation_pct: float = 12.0
    trailing_drawdown_pct: float = 4.5
    overbought_pnl_pct: float = 18.0
    overbought_rsi: float = 78.0
    options_stop_loss_pct: float = 45.0
    options_take_profit_pct: float = 65.0
    options_dte_exit: int = 10
    enable_day_trading_mode: bool = False
    enable_derivatives_auto_deploy: bool = False
    enable_futures_auto_deploy: bool = False
    enable_leveraged_etfs: bool = False
    enable_dynamic_watchlist: bool = True
    watchlist_max_long_candidates: int = 45
    watchlist_max_short_candidates: int = 18
    watchlist_refresh_minutes: int = 30
    enable_vol_adjusted_limits: bool = True
    target_annual_vol_pct: float = 25.0
    max_leverage_ratio: float = 1.0
    max_new_entries_per_cycle: int = 2
    max_open_positions: int = 24
    derivatives_budget_pct: float = 0.05
    options_min_dte: int = 7
    options_max_dte: int = 35
    intraday_stop_loss_pct: float = 4.0
    intraday_take_profit_pct: float = 10.0
    intraday_trailing_activation_pct: float = 4.0
    intraday_trailing_drawdown_pct: float = 1.5
    futures_stop_loss_pct: float = 25.0
    futures_take_profit_pct: float = 60.0
    cash_reserve_pct: float = 0.10
    cash_reserve_usd: float = 50_000.0
    min_deploy_buffer_usd: float = 25_000.0
    min_order_usd: float = 10_000.0
    max_single_position_pct: float = 0.08
    max_deploy_equity_pct: float = 0.08
    chart_interval: str = "15m"
    chart_period: str = "5d"

    @classmethod
    def from_dict(cls, raw: Optional[Dict[str, Any]]) -> "AutoPilotConfig":
        if not raw:
            return cls()
        valid = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        return cls(**valid)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def audit_candidate_reasoning(
    op: Dict[str, Any],
    cfg: AutoPilotConfig,
    ai_committee: Optional[Dict[str, Any]] = None,
    cand_ai_map: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Validate quantitative, technical, and AI Committee alignment for a candidate setup.
    Rejects backward-looking drift illusions (e.g., DOWNTREND / zero-momentum falling knives)
    and flags whether reasoning is solid enough for conditional day-trader-skill bypass.
    """
    sym = str(op.get("ticker") or "").strip().upper()
    bias = str(op.get("bias", "LONG")).upper()
    trend = str(op.get("trend") or "NEUTRAL").upper()
    momentum = int(op.get("momentum_score", 50) if op.get("momentum_score") is not None else 50)
    rsi14 = float(op.get("rsi14", 50.0) if op.get("rsi14") is not None else 50.0)
    mc_verdict = str(op.get("mc_verdict") or "MC_DISABLED").upper()
    mc_win = float(op.get("mc_prob_profit_pct", op.get("pop_cf_pct", 0.0)) or 0.0)
    mc_ret = float(op.get("mc_expected_return_pct", 0.0) or 0.0)
    mc_ev_usd = float(op.get("mc_expected_pnl_usd", op.get("expected_pnl_usd", 0.0)) or 0.0)
    mc_sharpe = float(op.get("mc_sharpe_est", 0.0) or 0.0)

    allowed_mc = {"MC_STRONG_BUY", "MC_BUY"}
    if cfg.allow_short_auto_deploy:
        allowed_mc.update({"MC_STRONG_SHORT", "MC_SELL_SHORT"})

    ai_comm = ai_committee or {}
    stance = str(ai_comm.get("portfolio_stance") or "NEUTRAL").upper()
    pos_verdicts = ai_comm.get("position_verdicts") or {}
    cand_map = cand_ai_map if cand_ai_map is not None else (ai_comm.get("candidate_verdicts") or {})
    cand_verdict = str((cand_map.get(sym) or {}).get("verdict") or "").upper()
    pos_action = str((pos_verdicts.get(sym) or {}).get("action") or "").upper()

    failures: List[str] = []
    if op.get("already_open"):
        failures.append("position already open")
    if bias == "SHORT" and not cfg.allow_short_auto_deploy:
        failures.append("short auto-deploy disabled")
    if cfg.enable_ai_committee_gate and cand_verdict == "VETO":
        failures.append("AI Committee candidate VETO")
    if cfg.enable_ai_committee_gate and stance == "DEFENSIVE" and pos_action in ("CUT_LOSS", "TIGHTEN_STOP"):
        failures.append(f"AI Committee {pos_action} conflict under DEFENSIVE stance")

    if cfg.enable_mc_decision_engine:
        if mc_verdict not in allowed_mc or mc_ev_usd <= 0:
            failures.append(f"MC verdict {mc_verdict} (EV=${mc_ev_usd:,.2f}) not approved")
        if bias == "LONG":
            if trend == "DOWNTREND":
                failures.append("counter-trend DOWNTREND setup")
            if momentum <= 25:
                failures.append(f"weak momentum ({momentum}/100 <= 25)")
            if rsi14 < 30.0:
                failures.append(f"RSI-14 ({rsi14:.1f}) in falling-knife oversold zone (< 30)")
        elif bias == "SHORT":
            if trend in ("UPTREND", "BULLISH_BREAKOUT"):
                failures.append(f"counter-trend {trend} short setup")
            if momentum >= 75:
                failures.append(f"strong bullish momentum ({momentum}/100 >= 75)")
            if rsi14 > 75.0 or rsi14 < 20.0:
                failures.append(f"RSI-14 ({rsi14:.1f}) outside short band [20, 75]")
    else:
        if op.get("committee_verdict") != "APPROVED" or float(op.get("expected_pnl_usd", 0.0)) <= 0:
            failures.append(f"Scanner verdict {op.get('committee_verdict')} not APPROVED")

    news_sent = float(op.get("news_sentiment", 0.0) or 0.0)
    news_cnt = int(op.get("news_count", 0) or 0)
    news_cats = set(op.get("news_catalysts") or [])
    news_bias = str(op.get("news_bias") or "NEUTRAL_NEWS").upper()
    if getattr(cfg, "enable_news_due_diligence", True) and news_cnt > 0:
        if bias == "LONG" and ((news_cnt >= 2 and news_sent <= -0.35) or ("LITIGATION_RISK" in news_cats and news_sent <= -0.20)):
            if cand_verdict != "BUY_CONFIRMED":
                failures.append(
                    f"News due diligence flag: bearish catalyst ({news_sent:+.2f}, {sorted(news_cats) or ['HEADLINES']}) requires AI Committee confirmation"
                )
        elif bias == "SHORT" and news_cnt >= 2 and news_sent >= 0.35:
            if cand_verdict != "BUY_CONFIRMED":
                failures.append(
                    f"News due diligence flag: bullish news surge ({news_sent:+.2f}) contradicts SHORT setup"
                )

    eligible = len(failures) == 0

    bypass_gaps: List[str] = []
    if not eligible:
        bypass_gaps.extend(failures)
    else:
        if mc_win < 52.0 or mc_ret < 1.0 or mc_sharpe < 0.10:
            bypass_gaps.append(f"MC edge below strict threshold (win={mc_win:.1f}%, ret={mc_ret:.2f}%, sharpe={mc_sharpe:.3f})")
        if getattr(cfg, "enable_news_due_diligence", True) and news_cnt > 0:
            if bias == "LONG" and news_sent <= -0.20:
                bypass_gaps.append(f"adverse news sentiment ({news_sent:+.2f}) blocks DayTraderSkill bypass")
            elif bias == "SHORT" and news_sent >= 0.20:
                bypass_gaps.append(f"bullish news sentiment ({news_sent:+.2f}) blocks DayTraderSkill bypass")
        if bias == "LONG":
            if trend not in ("UPTREND", "BULLISH_BREAKOUT"):
                bypass_gaps.append(f"trend {trend} not UPTREND/BULLISH_BREAKOUT")
            if momentum < 60:
                bypass_gaps.append(f"momentum {momentum} < 60")
            if not (35.0 <= rsi14 <= float(cfg.overbought_rsi)):
                bypass_gaps.append(f"RSI-14 {rsi14:.1f} outside [35, {float(cfg.overbought_rsi):.0f}]")
        elif bias == "SHORT":
            if trend not in ("DOWNTREND", "BEARISH_PULLBACK"):
                bypass_gaps.append(f"trend {trend} not DOWNTREND/BEARISH_PULLBACK")
            if momentum > 40:
                bypass_gaps.append(f"momentum {momentum} > 40")
            if not (28.0 <= rsi14 <= 65.0):
                bypass_gaps.append(f"RSI-14 {rsi14:.1f} outside [28, 65]")
        if pos_action in ("CUT_LOSS", "TIGHTEN_STOP"):
            bypass_gaps.append(f"existing position has {pos_action}")

    solid_for_bypass = eligible and len(bypass_gaps) == 0
    return {
        "ticker": sym,
        "bias": bias,
        "eligible": eligible,
        "solid_for_bypass": solid_for_bypass,
        "trend": trend,
        "momentum_score": momentum,
        "rsi14": round(rsi14, 1),
        "mc_verdict": mc_verdict,
        "mc_prob_profit_pct": round(mc_win, 1),
        "mc_expected_return_pct": round(mc_ret, 2),
        "mc_sharpe_est": round(mc_sharpe, 3),
        "ai_candidate_verdict": cand_verdict or "UNREVIEWED",
        "ai_position_action": pos_action or "NONE",
        "news_sentiment": round(news_sent, 3),
        "news_bias": news_bias,
        "news_count": news_cnt,
        "news_catalysts": sorted(news_cats),
        "failures": failures,
        "bypass_gaps": bypass_gaps,
    }


def compute_ticker_risk_adjusted_limit(
    op: Dict[str, Any],
    cfg: AutoPilotConfig,
) -> Dict[str, Any]:
    """
    Dynamically scale per-ticker equity and derivatives allocation limits using:
    - Annualized volatility (GsQuant vol or ATR-implied vol vs target_annual_vol_pct)
    - Tail risk (95% CVaR)
    - Risk-adjusted edge (Monte Carlo Sharpe & win probability)
    - Dollar-volume liquidity & beta / leveraged-ETF haircut
    """
    base_eq = float(getattr(cfg, "max_deploy_equity_pct", 0.15) or 0.15)
    base_deriv = float(getattr(cfg, "derivatives_budget_pct", 0.05) or 0.05)
    sym = str(op.get("ticker") or "").upper()

    if not getattr(cfg, "enable_vol_adjusted_limits", True):
        return {
            "ticker": sym,
            "equity_limit_pct": base_eq,
            "derivatives_limit_pct": base_deriv,
            "risk_multiplier": 1.0,
            "ann_vol_pct": float(op.get("gs_vol_pct") or 25.0),
        }

    spot = float(op.get("spot_price") or 0.0)
    atr14 = float(op.get("atr14") or 0.0)
    gs_vol = float(op.get("gs_vol_pct") or 0.0)
    if gs_vol > 0:
        ann_vol = gs_vol
    elif atr14 > 0 and spot > 0:
        ann_vol = (atr14 / spot) * np.sqrt(252.0) * 100.0
    else:
        ann_vol = 25.0

    target_vol = max(10.0, float(getattr(cfg, "target_annual_vol_pct", 25.0) or 25.0))
    vol_factor = float(np.clip(target_vol / max(10.0, ann_vol), 0.35, 1.35))

    cvar_95 = abs(float(op.get("mc_cvar_95_pct", op.get("cf_var_99_pct", 12.0)) or 12.0))
    tail_factor = float(np.clip(15.0 / cvar_95, 0.45, 1.0)) if cvar_95 > 15.0 else 1.0

    sharpe = float(op.get("mc_sharpe_est", op.get("gs_sharpe", 0.35)) or 0.35)
    win_prob = float(op.get("mc_prob_profit_pct", op.get("pop_cf_pct", 55.0)) or 55.0)
    if sharpe >= 0.75 and win_prob >= 60.0:
        edge_factor = 1.15
    elif sharpe < 0.15:
        edge_factor = 0.80
    else:
        edge_factor = 1.0

    avg_vol = float(op.get("avg_volume") or 1_000_000.0)
    dollar_vol = avg_vol * max(1.0, spot)
    if dollar_vol >= 200_000_000.0:
        liq_factor = 1.0
    elif dollar_vol >= 50_000_000.0:
        liq_factor = 0.85
    else:
        liq_factor = 0.65

    beta = abs(float(op.get("gs_beta") or 1.0))
    if op.get("is_leveraged_etf"):
        beta_factor = 0.55
    elif beta > 1.5:
        beta_factor = 0.80
    else:
        beta_factor = 1.0

    mult = float(np.clip(vol_factor * tail_factor * edge_factor * liq_factor * beta_factor, 0.25, 1.40))
    eq_lim = round(float(np.clip(base_eq * mult, 0.03, 0.22)), 4)
    deriv_lim = round(float(np.clip(base_deriv * mult, 0.015, 0.12)), 4)

    return {
        "ticker": sym,
        "equity_limit_pct": eq_lim,
        "derivatives_limit_pct": deriv_lim,
        "risk_multiplier": round(mult, 3),
        "ann_vol_pct": round(ann_vol, 2),
        "cvar_95_pct": round(cvar_95, 2),
        "factors": {
            "vol": round(vol_factor, 2),
            "tail": round(tail_factor, 2),
            "edge": round(edge_factor, 2),
            "liq": round(liq_factor, 2),
            "beta": round(beta_factor, 2),
        },
    }


def _can_bypass_day_trader_block(
    dts_res: Dict[str, Any],
    audit: Dict[str, Any],
    deploy_budget: float,
    total_eq: float,
    buying_power: float,
    cfg: AutoPilotConfig,
) -> Tuple[bool, str]:
    """
    Allow a one-shot conditional bypass of a day-trader-skill block ONLY when reasoning
    is strictly solid, R:R and hard risk/capital limits hold, and no core safety rule failed.
    """
    if not getattr(cfg, "allow_solid_reasoning_bypass", True):
        return False, "Solid-reasoning bypass disabled by config."
    if not audit.get("solid_for_bypass"):
        return False, f"Reasoning not solid enough for bypass ({'; '.join(audit.get('bypass_gaps') or ['Failed'])})"
    rr = float(dts_res.get("reward_risk_ratio") or 0.0)
    if rr < float(getattr(cfg, "day_trader_min_rr", 1.5)):
        return False, f"Reward:Risk {rr:.2f} < {cfg.day_trader_min_rr:.2f} (never bypassed)."
    max_cap_usd = total_eq * max(0.20, float(cfg.max_deploy_equity_pct) + 0.05)
    if deploy_budget > max_cap_usd:
        return False, f"Order ${deploy_budget:,.2f} exceeds true equity cap ${max_cap_usd:,.2f}."
    if (buying_power - deploy_budget) < float(cfg.cash_reserve_usd):
        return False, "Order would breach required cash reserve."

    non_bypassable_prefixes = ("format:", "asset:", "short:", "stop:", "loss:", "daily loss:", "reward:risk:", "blocked:")
    reasons = [str(r) for r in (dts_res.get("reasons") or [])]
    for r in reasons:
        rl = r.lower().strip()
        if any(rl.startswith(p) for p in non_bypassable_prefixes) or "missing" in rl:
            return False, f"Core safety rule blocked trade: {r}"
    return True, "Solid quantitative, technical, and AI Committee alignment verified; true equity & R:R limits satisfied."


def is_us_market_open(now_et: Optional[datetime.datetime] = None) -> bool:
    """Return True during regular US equity session (NYSE trading days, 09:30 to session close ET)."""
    from tools.market_calendar import is_nyse_trading_day, nyse_session_close_time

    dt = (now_et or datetime.datetime.now(ZoneInfo("America/New_York"))).astimezone(
        ZoneInfo("America/New_York")
    )
    if not is_nyse_trading_day(dt.date()):
        return False
    t = dt.time()
    return datetime.time(9, 30) <= t <= nyse_session_close_time(dt.date())


_JSON_LOCKS_GUARD = threading.Lock()
_JSON_THREAD_LOCKS: Dict[str, threading.RLock] = {}


def _get_json_thread_lock(target_path: str) -> threading.RLock:
    """Return the per-path reentrant thread lock guarding atomic JSON writes."""
    norm = os.path.normpath(os.path.abspath(target_path))
    with _JSON_LOCKS_GUARD:
        lock = _JSON_THREAD_LOCKS.get(norm)
        if lock is None:
            lock = threading.RLock()
            _JSON_THREAD_LOCKS[norm] = lock
        return lock


def _read_json_dict(path: str) -> Optional[Dict[str, Any]]:
    """Read a JSON object from disk with Windows-safe retry backoff on transient locks."""
    raw = str(path or "")
    if not raw or "\x00" in raw:
        return None
    target_path = os.path.normpath(os.path.abspath(raw))
    parent = os.path.normpath(os.path.abspath(os.path.dirname(target_path)))
    if not target_path.startswith(parent + os.sep) or not os.path.isfile(target_path):
        return None
    for attempt in range(6):
        try:
            with open(target_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except (PermissionError, OSError):
            if attempt < 5:
                time.sleep(0.02 * (attempt + 1))
        except Exception:
            return None
    return None


def load_auto_pilot_config(config_path: str = DEFAULT_CONFIG_PATH) -> AutoPilotConfig:
    data = _read_json_dict(config_path)
    if data is not None:
        try:
            return AutoPilotConfig.from_dict(data)
        except Exception:
            pass
    return AutoPilotConfig()


def _atomic_write_json(path: str, payload: Any) -> None:
    """Atomically write JSON with per-path locking, fsync, Windows retry backoff, and temp cleanup."""
    if "\x00" in str(path):
        raise ValueError("Invalid null byte in path")
    target_path = os.path.normpath(os.path.abspath(str(path)))
    parent = os.path.normpath(os.path.abspath(os.path.dirname(target_path)))
    if not target_path.startswith(parent + os.sep):
        raise ValueError(f"Unsafe JSON path: {target_path!r}")
    os.makedirs(parent, exist_ok=True)
    name = os.path.basename(target_path)
    lock_path = os.path.normpath(os.path.abspath(os.path.join(parent, f"{name}.lock")))
    if not lock_path.startswith(parent + os.sep):
        raise ValueError(f"Unsafe lock JSON path: {lock_path!r}")
    tmp_path = os.path.normpath(
        os.path.abspath(
            os.path.join(parent, f"{name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}")
        )
    )
    if not tmp_path.startswith(parent + os.sep):
        raise ValueError(f"Unsafe temp JSON path: {tmp_path!r}")

    with _get_json_thread_lock(target_path):
        with FileLock(lock_path, timeout=10.0):
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=2, default=str)
                    f.flush()
                    os.fsync(f.fileno())
                last_err: Optional[Exception] = None
                for attempt in range(12):
                    try:
                        os.replace(tmp_path, target_path)
                        return
                    except (PermissionError, OSError) as exc:
                        last_err = exc
                        if attempt < 11:
                            time.sleep(min(0.15, 0.02 * (attempt + 1)))
                if last_err is not None:
                    raise last_err
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass


def save_auto_pilot_config(cfg: AutoPilotConfig, config_path: str = DEFAULT_CONFIG_PATH) -> None:
    _atomic_write_json(config_path, cfg.to_dict())


def get_position_hwm_key(pos: Dict[str, Any]) -> str:
    """Return canonical high-water mark key (`trade_uuid`, else `pid:opened_at`, else `pid`)."""
    trade_uuid = str(pos.get("trade_uuid") or "").strip()
    if trade_uuid:
        return trade_uuid
    pid = str(pos.get("position_id") or "").strip()
    opened_at = str(pos.get("opened_at") or pos.get("entry_timestamp") or "").strip()
    if pid and opened_at:
        return f"{pid}:{opened_at}"
    return pid


def migrate_auto_pilot_state(
    state: Optional[Dict[str, Any]],
    open_positions: Optional[Sequence[Dict[str, Any]]] = None,
    *,
    prune_bare_pos_keys: bool = True,
) -> Dict[str, Any]:
    """
    Normalize Auto-Pilot runtime state and prune stale bare `POS_xxxx` high-water marks
    on startup or cycle refresh so closed/reused IDs cannot corrupt trailing profit locks.
    """
    cleaned = dict(state or {})
    hwm_in = dict(cleaned.get("high_water_marks") or {})
    hwm_out: Dict[str, Any] = {}

    if open_positions is not None:
        active_by_key: Dict[str, Dict[str, Any]] = {}
        for pos in open_positions:
            key = get_position_hwm_key(pos)
            if key:
                active_by_key[key] = pos
        for key, pos in active_by_key.items():
            pid = str(pos.get("position_id") or "").strip()
            opened_at = str(pos.get("opened_at") or pos.get("entry_timestamp") or "").strip()
            pid_ts_key = f"{pid}:{opened_at}" if (pid and opened_at) else ""
            if key in hwm_in:
                hwm_out[key] = hwm_in[key]
            elif pid_ts_key and pid_ts_key in hwm_in:
                hwm_out[key] = hwm_in[pid_ts_key]
            elif pid and pid in hwm_in and not prune_bare_pos_keys:
                hwm_out[key] = hwm_in[pid]
        # Keep non-bare active keys cleanly; drop stale bare `POS_xxxx` entries
        for k, v in hwm_in.items():
            if k in active_by_key and k not in hwm_out:
                hwm_out[k] = v
    else:
        for k, v in hwm_in.items():
            if prune_bare_pos_keys and _BARE_POS_KEY_RE.match(str(k or "").strip()):
                continue
            hwm_out[k] = v

    cleaned["high_water_marks"] = hwm_out
    cleaned.setdefault("mc_stats_cache", {})
    cleaned.setdefault("daily_circuit_breakers", {})
    cleaned.setdefault("symbol_exit_timestamps", {})
    cleaned.setdefault("symbol_daily_entries", {})
    cleaned.setdefault("last_cycle_ts", 0.0)
    cleaned.setdefault("last_summary", None)
    return cleaned


def _merge_cb_records(latest_state: Dict[str, Any], cur_state: Dict[str, Any]) -> None:
    """Merge flat daily_circuit_breakers dict without dropping same-day triggers or alert_dispatched."""
    cur_cb_rec = dict(cur_state.get("daily_circuit_breakers") or {})
    if not cur_cb_rec:
        return
    prev_cb_rec = dict(latest_state.get("daily_circuit_breakers") or {})
    if prev_cb_rec.get("date") != cur_cb_rec.get("date"):
        latest_state["daily_circuit_breakers"] = cur_cb_rec
        return
    merged_trigs = list(prev_cb_rec.get("triggers") or [])
    for tr_msg in cur_cb_rec.get("triggers") or []:
        if tr_msg not in merged_trigs:
            merged_trigs.append(tr_msg)
    prev_cb_rec.update(cur_cb_rec)
    prev_cb_rec["triggers"] = merged_trigs
    prev_cb_rec["tripped"] = bool(cur_cb_rec.get("tripped")) or bool(
        (latest_state.get("daily_circuit_breakers") or {}).get("tripped")
    )
    prev_cb_rec["alert_dispatched"] = bool(cur_cb_rec.get("alert_dispatched")) or bool(
        (latest_state.get("daily_circuit_breakers") or {}).get("alert_dispatched")
    )
    latest_state["daily_circuit_breakers"] = prev_cb_rec


def load_auto_pilot_state(state_path: str = DEFAULT_STATE_PATH) -> Dict[str, Any]:
    data = _read_json_dict(state_path)
    if data is not None:
        data.setdefault("high_water_marks", {})
        data.setdefault("mc_stats_cache", {})
        data.setdefault("daily_circuit_breakers", {})
        data.setdefault("symbol_exit_timestamps", {})
        data.setdefault("symbol_daily_entries", {})
        return data
    return {
        "high_water_marks": {},
        "mc_stats_cache": {},
        "daily_circuit_breakers": {},
        "symbol_exit_timestamps": {},
        "symbol_daily_entries": {},
        "last_cycle_ts": 0.0,
        "last_summary": None,
    }


def save_auto_pilot_state(state: Dict[str, Any], state_path: str = DEFAULT_STATE_PATH) -> None:
    _atomic_write_json(state_path, state)


def load_fast_daemon_status(status_path: str = DEFAULT_DAEMON_STATUS_PATH) -> Dict[str, Any]:
    data = _read_json_dict(status_path)
    if data is not None:
        return data
    return {"running": False, "pid": None, "ticks": 0}


def load_dynamic_watchlist(path: str = DEFAULT_DYNAMIC_WATCHLIST_PATH) -> Dict[str, Any]:
    """Load the self-revising dynamic watchlist state from JSON."""
    data = _read_json_dict(path)
    if data is not None:
        data.setdefault("longs", list(DEFAULT_LONG_CANDIDATES))
        data.setdefault("shorts", list(DEFAULT_SHORT_CANDIDATES))
        data.setdefault("ticker_stats", {})
        data.setdefault("last_discovery_ts", 0.0)
        data.setdefault("last_revision_et", None)
        return data
    return {
        "longs": list(DEFAULT_LONG_CANDIDATES),
        "shorts": list(DEFAULT_SHORT_CANDIDATES),
        "ticker_stats": {},
        "last_discovery_ts": 0.0,
        "last_revision_et": None,
    }


def save_dynamic_watchlist(payload: Dict[str, Any], path: str = DEFAULT_DYNAMIC_WATCHLIST_PATH) -> None:
    _atomic_write_json(path, payload)


def _is_us_tradable_symbol(sym: str) -> bool:
    s = str(sym or "").strip().upper()
    if not s or len(s) > 6:
        return False
    if "." in s or "=" in s or "^" in s or "/" in s:
        return False
    if "-" in s:
        base, suffix = s.split("-", 1)
        return 1 <= len(base) <= 5 and base.isalpha() and len(suffix) == 1 and suffix.isalpha()
    return s.isalpha()


_YF_SYMBOL_ALIASES: Dict[str, str] = {
    "BRK": "BRK-B",
    "BRK.B": "BRK-B",
    "BRK.A": "BRK-A",
}


def _normalize_yf_symbol(sym: str) -> str:
    """Normalize broker/news ticker variants (e.g., BRK, BRK.B) to Yahoo Finance format (BRK-B)."""
    s = str(sym or "").strip().upper()
    if s in _YF_SYMBOL_ALIASES:
        return _YF_SYMBOL_ALIASES[s]
    if "." in s and len(s) <= 7:
        base, suffix = s.split(".", 1)
        if 1 <= len(base) <= 5 and len(suffix) == 1 and base.isalpha() and suffix.isalpha():
            return f"{base}-{suffix}"
    return s


def _load_external_watchlist_symbols() -> List[str]:
    """Pull user-saved symbols from journal/watchlist.json and watchlist.txt."""
    out: List[str] = []
    try:
        from tools.ticker_search import load_saved_watchlist
        for s in load_saved_watchlist():
            su = str(s or "").strip().upper()
            if _is_us_tradable_symbol(su):
                out.append(su)
    except Exception:
        pass
    wl_txt = os.path.join(PROJECT_DIR, "watchlist.txt")
    if os.path.isfile(wl_txt):
        try:
            with open(wl_txt, "r", encoding="utf-8") as f:
                for line in f:
                    raw = line.strip()
                    if not raw or raw.startswith("#"):
                        continue
                    sym = raw.split("-")[0].split()[0].strip().upper()
                    if _is_us_tradable_symbol(sym):
                        out.append(sym)
        except Exception:
            pass
    return list(dict.fromkeys(out))


def discover_live_market_movers(max_per_bucket: int = 8) -> Dict[str, List[str]]:
    """
    Best-effort live discovery of liquid US market movers via yfinance screeners
    (day_gainers, most_actives, day_losers). Never raises on network/API errors.
    """
    gainers: List[str] = []
    losers: List[str] = []
    if not hasattr(yf, "screen"):
        return {"longs": gainers, "shorts": losers}

    for q_name, target in (("day_gainers", gainers), ("most_actives", gainers), ("day_losers", losers)):
        try:
            res = yf.screen(q_name, count=max_per_bucket)
            quotes = (res or {}).get("quotes") or []
            for q in quotes:
                sym = str(q.get("symbol") or "").strip().upper()
                if not _is_us_tradable_symbol(sym):
                    continue
                px = float(q.get("regularMarketPrice") or 0.0)
                vol = float(q.get("regularMarketVolume") or 0.0)
                if px >= 5.0 and vol >= 500_000:
                    target.append(sym)
        except Exception:
            continue

    return {
        "longs": list(dict.fromkeys(gainers))[: max_per_bucket * 2],
        "shorts": list(dict.fromkeys(losers))[:max_per_bucket],
    }


def save_fast_daemon_status(status: Dict[str, Any], status_path: str = DEFAULT_DAEMON_STATUS_PATH) -> None:
    _atomic_write_json(status_path, status)


def _append_log_record(record: Dict[str, Any], log_path: str = DEFAULT_LOG_PATH) -> None:
    targets = [log_path]
    if os.path.normpath(os.path.abspath(log_path)) == os.path.normpath(os.path.abspath(DEFAULT_LOG_PATH)):
        targets.append(SIDECAR_LOG_PATH)
    for path in targets:
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, default=str) + "\n")
        except Exception:
            pass


def read_recent_auto_logs(limit: int = 20, log_path: str = DEFAULT_LOG_PATH) -> List[Dict[str, Any]]:
    target = log_path if os.path.isfile(log_path) else SIDECAR_LOG_PATH
    if not os.path.isfile(target) or limit <= 0:
        return []
    try:
        # Tail-read up to max(512KB, limit * 8KB) so multi-MB logs never bloat UI refreshes.
        max_bytes = max(512 * 1024, int(limit) * 8192)
        with open(target, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - max_bytes)
            f.seek(start)
            raw = f.read().decode("utf-8", errors="ignore")
        if start > 0:
            nl = raw.find("\n")
            raw = raw[nl + 1:] if nl >= 0 else ""
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        out: List[Dict[str, Any]] = []
        for ln in lines[-int(limit):]:
            try:
                out.append(json.loads(ln))
            except Exception:
                continue
        out.reverse()
        return out
    except Exception:
        return []


def _extract_ticker_df(raw_df: pd.DataFrame, ticker: str, single_mode: bool) -> pd.DataFrame:
    """Normalize yfinance download DataFrame (single or MultiIndex) into standard OHLCV columns."""
    if raw_df is None or raw_df.empty:
        return pd.DataFrame()
    df = pd.DataFrame()
    try:
        if single_mode and not isinstance(raw_df.columns, pd.MultiIndex):
            df = raw_df.copy()
        elif isinstance(raw_df.columns, pd.MultiIndex):
            lvl0 = raw_df.columns.get_level_values(0)
            lvl1 = raw_df.columns.get_level_values(1)
            if ticker in lvl0:
                df = raw_df[ticker].copy()
            elif ticker in lvl1:
                df = raw_df.xs(ticker, axis=1, level=1).copy()
        else:
            df = raw_df.copy()
    except Exception:
        return pd.DataFrame()

    if df.empty or "Close" not in df.columns:
        return pd.DataFrame()
    df = df.dropna(subset=["Close"]).copy()
    return df


def batch_fetch_ohlcv(
    tickers: List[str],
    period: str = "5d",
    interval: str = "15m",
    ttl_seconds: Optional[float] = None,
) -> Dict[str, pd.DataFrame]:
    """
    Fetch OHLCV history for many tickers in one batched yf.download call with per-symbol TTL cache.
    Empty or failed fetches are NOT cached so subsequent ticks retry cleanly.
    """
    clean = sorted({str(t).strip().upper() for t in tickers if str(t).strip()})
    if not clean:
        return {}

    if ttl_seconds is None:
        ttl_seconds = 15.0 if interval in ("1m", "2m", "5m", "15m", "30m", "60m", "1h") else 60.0

    now = time.monotonic()
    out: Dict[str, pd.DataFrame] = {}
    missing_syms: List[str] = []
    with _CACHE_LOCK:
        for sym in clean:
            cached = _CHART_CACHE.get((sym, period, interval))
            if cached and (now - cached[0]) < ttl_seconds and not cached[1].empty:
                out[sym] = cached[1].copy()
            else:
                missing_syms.append(sym)

    if not missing_syms:
        return out

    yf_map: Dict[str, str] = {sym: _normalize_yf_symbol(sym) for sym in missing_syms}
    yf_clean = sorted(set(yf_map.values()))
    fetched_frames: Dict[str, pd.DataFrame] = {}
    try:
        raw = yf.download(
            tickers=yf_clean if len(yf_clean) > 1 else yf_clean[0],
            period=period,
            interval=interval,
            group_by="ticker",
            threads=True,
            progress=False,
            auto_adjust=False,
        )
        single_mode = len(yf_clean) == 1
        for orig_sym, yf_sym in yf_map.items():
            df = _extract_ticker_df(raw, yf_sym, single_mode=single_mode)
            if not df.empty:
                fetched_frames[orig_sym] = df
                out[orig_sym] = df
    except Exception:
        pass

    if fetched_frames:
        ts_store = time.monotonic()
        with _CACHE_LOCK:
            for orig_sym, df_ok in fetched_frames.items():
                _CHART_CACHE[(orig_sym, period, interval)] = (ts_store, df_ok.copy())
    return out


def clear_chart_cache() -> None:
    with _CACHE_LOCK:
        _CHART_CACHE.clear()


def compute_technical_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Attach EMA9, EMA21, SMA50, Bollinger Bands, RSI14, MACD, ATR14, and VWAP to OHLCV DataFrame."""
    if df is None or df.empty or "Close" not in df.columns:
        return pd.DataFrame()

    out = df.copy()
    close = out["Close"].astype(float)
    high = out["High"].astype(float) if "High" in out.columns else close
    low = out["Low"].astype(float) if "Low" in out.columns else close
    vol = out["Volume"].astype(float) if "Volume" in out.columns else pd.Series(0.0, index=out.index)

    out["EMA9"] = close.ewm(span=9, adjust=False).mean()
    out["EMA21"] = close.ewm(span=21, adjust=False).mean()
    out["SMA50"] = close.rolling(window=50, min_periods=10).mean()

    bb_mid = close.rolling(window=20, min_periods=5).mean()
    bb_std = close.rolling(window=20, min_periods=5).std().fillna(0.0)
    out["BB_MID"] = bb_mid
    out["BB_UPPER"] = bb_mid + 2.0 * bb_std
    out["BB_LOWER"] = bb_mid - 2.0 * bb_std

    delta = close.diff()
    gain = delta.clip(lower=0.0).rolling(window=14, min_periods=5).mean()
    loss = (-delta.clip(upper=0.0)).rolling(window=14, min_periods=5).mean()
    rs = gain / loss.replace(0.0, np.nan)
    out["RSI14"] = (100.0 - (100.0 / (1.0 + rs))).fillna(50.0)

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    out["MACD"] = ema12 - ema26
    out["MACD_SIGNAL"] = out["MACD"].ewm(span=9, adjust=False).mean()
    out["MACD_HIST"] = out["MACD"] - out["MACD_SIGNAL"]

    prev_close = close.shift(1).fillna(close)
    tr = pd.concat(
        [(high - low).abs(), (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    out["ATR14"] = tr.rolling(window=14, min_periods=3).mean().fillna(0.0)

    typical = (high + low + close) / 3.0
    roll_pv = (typical * vol).rolling(window=20, min_periods=1).sum()
    roll_v = vol.rolling(window=20, min_periods=1).sum().replace(0.0, np.nan)
    out["VWAP20"] = (roll_pv / roll_v).fillna(close)

    return out


def summarize_chart_signal(df_ind: pd.DataFrame, ticker: str) -> Dict[str, Any]:
    """Compute a concise technical readout (trend, RSI, MACD, support/resistance, momentum score)."""
    if df_ind is None or df_ind.empty or len(df_ind) < 3:
        return {
            "ticker": ticker,
            "available": False,
            "last_close": 0.0,
            "rsi14": 50.0,
            "ema9": 0.0,
            "ema21": 0.0,
            "macd_hist": 0.0,
            "atr14": 0.0,
            "vwap20": 0.0,
            "support_20": 0.0,
            "resistance_20": 0.0,
            "bb_position_pct": 50.0,
            "rvol": 1.0,
            "trend": "UNAVAILABLE",
            "momentum_score": 50,
            "change_1bar_pct": 0.0,
        }

    last = df_ind.iloc[-1]
    prev = df_ind.iloc[-2]
    last_close = float(last["Close"])
    prev_close = float(prev["Close"]) if float(prev["Close"]) > 0 else last_close
    ema9 = float(last.get("EMA9", last_close))
    ema21 = float(last.get("EMA21", last_close))
    rsi14 = float(last.get("RSI14", 50.0))
    macd_hist = float(last.get("MACD_HIST", 0.0))
    atr14 = float(last.get("ATR14", 0.0))
    vwap20 = float(last.get("VWAP20", last_close))

    tail20 = df_ind.tail(20)
    sup20 = float(tail20["Low"].min()) if "Low" in tail20.columns else float(tail20["Close"].min())
    res20 = float(tail20["High"].max()) if "High" in tail20.columns else float(tail20["Close"].max())

    bb_u = float(last.get("BB_UPPER", last_close))
    bb_l = float(last.get("BB_LOWER", last_close))
    bb_span = max(1e-6, bb_u - bb_l)
    bb_pos = max(0.0, min(100.0, ((last_close - bb_l) / bb_span) * 100.0))

    rvol = 1.0
    if "Volume" in df_ind.columns:
        vols = df_ind["Volume"].astype(float).dropna()
        if len(vols) >= 5 and float(vols.tail(20).mean()) > 0:
            rvol = round(float(vols.iloc[-1]) / float(vols.tail(20).mean()), 2)

    score = 50
    if last_close > ema9:
        score += 10
    else:
        score -= 10
    if ema9 > ema21:
        score += 15
    else:
        score -= 15
    if macd_hist > 0:
        score += 10
    else:
        score -= 10
    if last_close > vwap20:
        score += 8
    else:
        score -= 8
    if 45.0 <= rsi14 <= 70.0:
        score += 7
    elif rsi14 > 78.0:
        score -= 6
    elif rsi14 < 35.0:
        score -= 10

    score = int(max(0, min(100, score)))
    if ema9 > ema21 and last_close > ema9 and macd_hist > 0:
        trend = "BULLISH_BREAKOUT" if bb_pos >= 80 else "UPTREND"
    elif ema9 < ema21 and last_close < ema9 and macd_hist < 0:
        trend = "DOWNTREND"
    elif ema9 < ema21 or macd_hist < 0:
        trend = "BEARISH_PULLBACK"
    else:
        trend = "CONSOLIDATION"

    return {
        "ticker": ticker,
        "available": True,
        "last_close": round(last_close, 2),
        "rsi14": round(rsi14, 1),
        "ema9": round(ema9, 2),
        "ema21": round(ema21, 2),
        "macd_hist": round(macd_hist, 4),
        "atr14": round(atr14, 2),
        "vwap20": round(vwap20, 2),
        "support_20": round(sup20, 2),
        "resistance_20": round(res20, 2),
        "bb_position_pct": round(bb_pos, 1),
        "rvol": rvol,
        "trend": trend,
        "momentum_score": score,
        "change_1bar_pct": round(((last_close - prev_close) / prev_close) * 100.0, 2),
    }


def evaluate_position_risk_and_chart(
    pos: Dict[str, Any],
    chart_sig: Dict[str, Any],
    cfg: AutoPilotConfig,
    high_water_marks: Dict[str, float],
) -> Dict[str, Any]:
    """
    Evaluate an open position against stop-loss, trailing profit-lock, take-profit,
    options theta cliff, and live chart technicals to maximize profit and minimize loss.
    """
    pid = pos["position_id"]
    sym = str(pos.get("symbol") or "").upper()
    asset_class = str(pos.get("asset_class") or "Equities")
    side = str(pos.get("side") or "BUY").upper()
    entry_px = float(pos.get("entry_price", 0.0) or 0.0)
    curr_px = float(pos.get("current_price", entry_px) or entry_px)
    pnl_usd = float(pos.get("unrealized_pnl", 0.0) or 0.0)
    pnl_pct = float(pos.get("unrealized_pnl_pct", 0.0) or 0.0)

    hwm_key = get_position_hwm_key(pos)
    prev_peak = float(
        high_water_marks.get(
            hwm_key,
            high_water_marks.get(pid, pnl_pct),
        )
    )
    peak_pnl_pct = round(max(prev_peak, pnl_pct), 2)
    if hwm_key:
        high_water_marks[hwm_key] = peak_pnl_pct

    should_close = False
    trigger_type = "HOLD"
    reason = ""

    rsi14 = float(chart_sig.get("rsi14", 50.0))
    trend = str(chart_sig.get("trend", "UNAVAILABLE"))
    macd_hist = float(chart_sig.get("macd_hist", 0.0))
    ema9 = float(chart_sig.get("ema9", 0.0))
    ema21 = float(chart_sig.get("ema21", 0.0))

    if asset_class == "Options":
        opt_meta = pos.get("option_meta") or {}
        exp_str = str(opt_meta.get("expiration") or "")
        dte_rem = 999
        if exp_str:
            try:
                dte_rem = (datetime.date.fromisoformat(exp_str) - datetime.date.today()).days
            except Exception:
                pass

        stop_level_pct = -abs(cfg.options_stop_loss_pct)
        target_level_pct = abs(cfg.options_take_profit_pct)
        trailing_floor_pct = round(peak_pnl_pct - (cfg.trailing_drawdown_pct * 2.0), 2) if peak_pnl_pct >= 25.0 else stop_level_pct

        if pnl_pct >= target_level_pct:
            should_close = True
            trigger_type = "TAKE_PROFIT"
            reason = f"Take-Profit Target Hit (+{pnl_pct:.1f}% option gain >= +{target_level_pct:.0f}%)"
        elif pnl_pct <= stop_level_pct:
            should_close = True
            trigger_type = "STOP_LOSS"
            reason = f"Options Risk Stop Hit ({pnl_pct:.1f}% <= {stop_level_pct:.0f}%)"
        elif dte_rem <= cfg.options_dte_exit:
            should_close = True
            trigger_type = "THETA_CLIFF"
            reason = f"Theta Cliff Roll/Exit ({dte_rem} DTE <= {cfg.options_dte_exit})"
        elif cfg.enable_trailing_stop and pnl_pct > 1.0 and peak_pnl_pct >= 25.0 and pnl_pct <= trailing_floor_pct:
            should_close = True
            trigger_type = "TRAILING_LOCK"
            reason = f"Option Trailing Profit Lock (Peak +{peak_pnl_pct:.1f}% -> {pnl_pct:.1f}%)"
    elif asset_class == "Futures":
        stop_level_pct = -abs(getattr(cfg, "futures_stop_loss_pct", 25.0))
        target_level_pct = abs(getattr(cfg, "futures_take_profit_pct", 60.0))
        fut_trail_act = 20.0
        fut_trail_dd = 8.0
        trailing_floor_pct = (
            round(peak_pnl_pct - fut_trail_dd, 2)
            if peak_pnl_pct >= fut_trail_act
            else stop_level_pct
        )

        if pnl_pct <= stop_level_pct:
            should_close = True
            trigger_type = "STOP_LOSS"
            reason = f"Futures Margin Stop Hit ({pnl_pct:.1f}% <= {stop_level_pct:.1f}%)"
        elif pnl_pct >= target_level_pct:
            should_close = True
            trigger_type = "TAKE_PROFIT"
            reason = f"Futures Profit-Taking Target Hit (+{pnl_pct:.1f}% >= +{target_level_pct:.0f}%)"
        elif cfg.enable_trailing_stop and pnl_pct > 1.0 and peak_pnl_pct >= fut_trail_act and pnl_pct <= trailing_floor_pct:
            should_close = True
            trigger_type = "TRAILING_LOCK"
            reason = f"Futures Trailing Profit Lock (Peak +{peak_pnl_pct:.1f}% -> {pnl_pct:.1f}%)"
    else:
        strat_str = str(pos.get("strategy_type") or "").lower()
        is_intraday_pos = bool(
            getattr(cfg, "enable_day_trading_mode", False)
            and any(tag in strat_str for tag in ("day-trade", "intraday", "orb", "leveraged", "scalp"))
        )
        atr_bands = pos.get("atr_exit_bands") if isinstance(pos.get("atr_exit_bands"), dict) else {}
        eff_sl_pct = float(
            atr_bands.get("stop_loss_pct")
            or (getattr(cfg, "intraday_stop_loss_pct", 4.0) if is_intraday_pos else cfg.equity_stop_loss_pct)
        )
        eff_tp_pct = float(
            atr_bands.get("take_profit_pct")
            or (getattr(cfg, "intraday_take_profit_pct", 10.0) if is_intraday_pos else cfg.equity_take_profit_pct)
        )
        eff_t_act = float(
            atr_bands.get("trailing_activation_pct")
            or (getattr(cfg, "intraday_trailing_activation_pct", 4.0) if is_intraday_pos else cfg.trailing_activation_pct)
        )
        eff_t_dd = float(
            atr_bands.get("trailing_drawdown_pct")
            or (getattr(cfg, "intraday_trailing_drawdown_pct", 1.5) if is_intraday_pos else cfg.trailing_drawdown_pct)
        )

        stop_level_pct = -abs(eff_sl_pct)
        target_level_pct = abs(eff_tp_pct)
        trailing_floor_pct = (
            round(peak_pnl_pct - eff_t_dd, 2)
            if peak_pnl_pct >= eff_t_act
            else stop_level_pct
        )

        # Chart alignment check (for BUY vs SELL short)
        chart_bearish_for_pos = (
            (side == "BUY" and ema9 > 0 and ema21 > 0 and ema9 < ema21 and macd_hist < 0)
            or (side == "SELL" and ema9 > 0 and ema21 > 0 and ema9 > ema21 and macd_hist > 0)
        )

        if pnl_pct <= stop_level_pct:
            should_close = True
            trigger_type = "STOP_LOSS"
            reason = f"Hard Stop-Loss Hit ({pnl_pct:.1f}% <= {stop_level_pct:.1f}%)"
        elif pnl_pct >= target_level_pct:
            should_close = True
            trigger_type = "TAKE_PROFIT"
            reason = f"Equity Profit-Taking Target Hit (+{pnl_pct:.1f}% >= +{target_level_pct:.0f}%)"
        elif cfg.enable_trailing_stop and pnl_pct > 1.0 and peak_pnl_pct >= eff_t_act and pnl_pct <= trailing_floor_pct:
            should_close = True
            trigger_type = "TRAILING_LOCK"
            reason = f"Trailing Profit Lock (Peak +{peak_pnl_pct:.1f}% -> {pnl_pct:.1f}%)"
        elif pnl_pct >= cfg.overbought_pnl_pct and (
            (side == "BUY" and rsi14 >= cfg.overbought_rsi)
            or (side == "SELL" and rsi14 <= (100.0 - cfg.overbought_rsi))
        ):
            should_close = True
            trigger_type = "OVERBOUGHT_LOCK"
            reason = f"Extreme RSI Profit Lock (+{pnl_pct:.1f}%, RSI14={rsi14:.1f})"
        elif cfg.enable_chart_breakdown_exit and pnl_pct <= (-3.0 if is_intraday_pos else -6.0) and chart_bearish_for_pos:
            should_close = True
            trigger_type = "CHART_BREAKDOWN"
            reason = f"Chart Breakdown Exit ({pnl_pct:.1f}%, {trend}, MACD={macd_hist:+.3f})"
        elif chart_bearish_for_pos and pnl_pct < 0:
            trigger_type = "RISK_WARNING"
        elif pnl_pct >= eff_t_act * 0.75:
            trigger_type = "PROFIT_RUNNING"

    # Compute visual stop & target price levels for Equities (used on charts)
    if asset_class not in ("Options", "Futures") and entry_px > 0:
        if side == "BUY":
            stop_price = round(entry_px * (1.0 - abs(eff_sl_pct) / 100.0), 2)
            target_price = round(entry_px * (1.0 + abs(eff_tp_pct) / 100.0), 2)
            trailing_price = (
                round(entry_px * (1.0 + trailing_floor_pct / 100.0), 2)
                if peak_pnl_pct >= eff_t_act
                else None
            )
        else:
            stop_price = round(entry_px * (1.0 + abs(eff_sl_pct) / 100.0), 2)
            target_price = round(entry_px * (1.0 - abs(eff_tp_pct) / 100.0), 2)
            trailing_price = (
                round(entry_px * (1.0 - trailing_floor_pct / 100.0), 2)
                if peak_pnl_pct >= eff_t_act
                else None
            )
    else:
        stop_price = pos.get("stop_loss_price")
        target_price = pos.get("take_profit_price")
        trailing_price = None

    return {
        "position_id": pid,
        "symbol": sym,
        "display_symbol": pos.get("contract_symbol") or sym,
        "asset_class": asset_class,
        "side": side,
        "quantity": float(pos.get("quantity", 0.0) or 0.0),
        "entry_price": round(entry_px, 2),
        "current_price": round(curr_px, 2),
        "unrealized_pnl": round(pnl_usd, 2),
        "unrealized_pnl_pct": round(pnl_pct, 2),
        "peak_pnl_pct": peak_pnl_pct,
        "trailing_floor_pct": trailing_floor_pct,
        "dist_to_stop_pct": round(pnl_pct - stop_level_pct, 2),
        "dist_to_target_pct": round(target_level_pct - pnl_pct, 2),
        "stop_price": stop_price,
        "target_price": target_price,
        "trailing_price": trailing_price,
        "rsi14": rsi14,
        "trend": trend,
        "momentum_score": int(chart_sig.get("momentum_score", 50)),
        "should_close": should_close,
        "trigger_type": trigger_type,
        "close_reason": reason,
    }


class AutoPortfolioManager:
    """
    Integrated active portfolio automation & real-time chart monitor.
    """

    def __init__(
        self,
        engine: Optional[PaperTradingEngine] = None,
        config_path: str = DEFAULT_CONFIG_PATH,
        state_path: str = DEFAULT_STATE_PATH,
        log_path: str = DEFAULT_LOG_PATH,
        ai_cache_path: Optional[str] = None,
        desk_v2_config: Optional[DeskV2Config] = None,
        desk_v2_config_path: Optional[str] = None,
        blocked_trades_log_path: Optional[str] = None,
        shadow_trades_log_path: Optional[str] = None,
        alert_dispatcher: Any = None,
    ):
        self.engine = engine or get_paper_trading_engine()
        self.config_path = config_path
        self.state_path = state_path
        self.log_path = log_path
        self.scanner = AlgoOpportunityScanner()
        self.gs_quant = GsQuantBridge()
        resolved_ai_cache = ai_cache_path or (
            DEFAULT_AI_CACHE_PATH
            if state_path == DEFAULT_STATE_PATH
            else os.path.join(os.path.dirname(state_path), "ai_committee_cache.json")
        )
        self.ai_committee = AIPortfolioCommittee(cache_path=resolved_ai_cache)
        self.dynamic_watchlist_path = (
            DEFAULT_DYNAMIC_WATCHLIST_PATH
            if state_path == DEFAULT_STATE_PATH
            else os.path.join(os.path.dirname(state_path), "dynamic_watchlist.json")
        )
        self._desk_v2_config_override = desk_v2_config
        self.desk_v2_config_path = desk_v2_config_path or str(DEFAULT_DESK_V2_CONFIG_PATH)
        self.blocked_trades_log_path = blocked_trades_log_path or (
            str(DEFAULT_BLOCKED_TRADES_LOG_PATH)
            if state_path == DEFAULT_STATE_PATH
            else os.path.join(os.path.dirname(state_path), "blocked_trades.jsonl")
        )
        self.shadow_trades_log_path = shadow_trades_log_path or (
            str(DEFAULT_SHADOW_TRADES_LOG_PATH)
            if state_path == DEFAULT_STATE_PATH
            else os.path.join(os.path.dirname(state_path), "shadow_trades.jsonl")
        )
        self.alert_dispatcher = alert_dispatcher
        self._last_macro_signals: Dict[str, Dict[str, Any]] = {}

        # Migrate auto-pilot state if already persisted on disk (prune stale bare POS_xxxx keys)
        if os.path.isfile(self.state_path):
            try:
                cur_pf = self.engine.load_portfolio()
                st_cur = load_auto_pilot_state(self.state_path)
                migrated = migrate_auto_pilot_state(st_cur, open_positions=cur_pf.get("positions", []))
                if migrated.get("high_water_marks") != st_cur.get("high_water_marks"):
                    save_auto_pilot_state(migrated, self.state_path)
            except Exception as exc:
                logger.debug("AutoPilot state migration skipped on init: %s", exc)

    def _mutate_state_atomic(
        self,
        mutator: Any,
        *,
        open_positions: Optional[Sequence[Dict[str, Any]]] = None,
        save_if_changed_only: bool = False,
    ) -> Dict[str, Any]:
        """Atomically reload, merge, prune HWM against fresh positions, and persist state."""
        target_path = os.path.normpath(os.path.abspath(str(self.state_path)))
        parent = os.path.normpath(os.path.abspath(os.path.dirname(target_path)))
        lock_path = os.path.normpath(os.path.abspath(f"{target_path}.state.lock"))
        os.makedirs(parent, exist_ok=True)
        with _STATE_LOCK:
            with FileLock(lock_path, timeout=10.0):
                state_exists = os.path.isfile(target_path)
                raw = load_auto_pilot_state(target_path)
                before_json = json.dumps(raw, sort_keys=True, default=str) if state_exists else ""
                fresh_positions = (
                    list(open_positions)
                    if open_positions is not None
                    else list(self.engine.load_portfolio().get("positions", []))
                )
                cur = migrate_auto_pilot_state(raw, open_positions=fresh_positions)
                mutator(cur)
                merged = migrate_auto_pilot_state(cur, open_positions=fresh_positions)
                if not save_if_changed_only or not state_exists or json.dumps(merged, sort_keys=True, default=str) != before_json:
                    save_auto_pilot_state(merged, target_path)
                return merged

    def _exclude_issue(
        self,
        *,
        alert_type: str,
        step_name: str,
        exc: Exception,
        symbol: str = "PORTFOLIO",
        position_id: str = "",
        severity: str = "WARNING",
    ) -> Dict[str, Any]:
        """Log an isolated bug/issue, exclude it from halting the portfolio, and ping Telegram."""
        sym = (symbol or "PORTFOLIO").strip().upper()
        err_detail = f"{type(exc).__name__}: {exc}"
        msg = (
            f"Excluded faulty {step_name} for {sym}"
            + (f" ({position_id})" if position_id else "")
            + f": {err_detail}. Portfolio state preserved untouched."
        )
        logger.exception("%s", msg)
        from tools.alert_dispatcher import dispatch_system_issue_alert
        dispatch_system_issue_alert(
            alert_type=alert_type,
            severity=severity,
            message=msg,
            symbol=sym,
            metrics={"step": step_name, "position_id": position_id or "N/A"},
            dispatcher=self.alert_dispatcher,
        )
        try:
            from tools.antigravity_autofix import dispatch_issue_to_antigravity
            import traceback
            dispatch_issue_to_antigravity(
                alert_type=alert_type,
                step_name=step_name,
                message=msg,
                symbol=sym,
                traceback_text=traceback.format_exc(),
                metrics={"position_id": position_id or "N/A"},
            )
        except Exception as agy_exc:
            logger.warning("Antigravity escalation skipped: %s", agy_exc)
        return {
            "action": "ERROR_EXCLUDED",
            "step": step_name,
            "symbol": sym,
            "position_id": position_id,
            "ok": False,
            "reason": err_detail,
        }

    def get_desk_v2_config(self) -> DeskV2Config:
        if self._desk_v2_config_override is not None:
            return self._desk_v2_config_override
        return load_desk_v2_config(self.desk_v2_config_path)

    def get_risk_budget_engine(self) -> RiskBudgetEngine:
        return RiskBudgetEngine(
            config=self.get_desk_v2_config(),
            blocked_trades_log_path=self.blocked_trades_log_path,
        )

    def get_active_candidate_universe(self, cfg: Optional[AutoPilotConfig] = None) -> Tuple[List[str], List[str], Dict[str, Any]]:
        """
        Build the active long/short candidate lists by combining:
        1. Persisted self-revised dynamic watchlist (journal/dynamic_watchlist.json)
        2. User watchlists (journal/watchlist.json + watchlist.txt)
        3. Widened multi-sector baseline & periodic live market movers (when stale)
        """
        cfg = cfg or self.get_config()
        if not getattr(cfg, "enable_dynamic_watchlist", True):
            return list(DEFAULT_LONG_CANDIDATES), list(DEFAULT_SHORT_CANDIDATES), {"enabled": False}

        dw = load_dynamic_watchlist(self.dynamic_watchlist_path)
        now_ts = time.time()
        refresh_sec = max(60.0, float(getattr(cfg, "watchlist_refresh_minutes", 30) or 30) * 60.0)
        last_disc = float(dw.get("last_discovery_ts") or 0.0)

        discovered = {"longs": [], "shorts": []}
        if (now_ts - last_disc) >= refresh_sec:
            discovered = discover_live_market_movers(max_per_bucket=8)
            dw["last_discovery_ts"] = now_ts

        news_discovered: List[str] = []
        if getattr(cfg, "enable_news_discovery", True):
            try:
                from tools.google_news_scraper import get_cached_market_news_intel
                known_u = set(DEFAULT_LONG_CANDIDATES) | set(DEFAULT_SHORT_CANDIDATES) | set(dw.get("longs") or [])
                news_ttl = max(300.0, float(getattr(cfg, "news_cache_ttl_minutes", 15) or 15) * 60.0)
                n_intel = get_cached_market_news_intel(
                    known_universe=known_u,
                    ttl_seconds=news_ttl,
                )
                for sym in (n_intel.get("discovered_tickers") or [])[:12]:
                    su = str(sym or "").strip().upper()
                    if _is_us_tradable_symbol(su):
                        news_discovered.append(su)
            except Exception:
                news_discovered = []

        ext_syms = _load_external_watchlist_symbols()
        max_longs = max(15, int(getattr(cfg, "watchlist_max_long_candidates", 45) or 45))
        max_shorts = max(8, int(getattr(cfg, "watchlist_max_short_candidates", 18) or 18))

        merged_longs = list(dict.fromkeys(
            list(CORE_BENCHMARK_SYMBOLS)
            + ext_syms
            + discovered["longs"]
            + news_discovered
            + list(dw.get("longs") or [])
            + list(DEFAULT_LONG_CANDIDATES)
        ))[:max_longs]

        merged_shorts = list(dict.fromkeys(
            discovered["shorts"]
            + list(dw.get("shorts") or [])
            + list(DEFAULT_SHORT_CANDIDATES)
        ))[:max_shorts]

        if discovered["longs"] or discovered["shorts"] or news_discovered or (now_ts - last_disc) >= refresh_sec:
            dw["longs"] = merged_longs
            dw["shorts"] = merged_shorts
            save_dynamic_watchlist(dw, self.dynamic_watchlist_path)

        return merged_longs, merged_shorts, {
            "enabled": True,
            "long_count": len(merged_longs),
            "short_count": len(merged_shorts),
            "discovered_longs": discovered["longs"],
            "discovered_shorts": discovered["shorts"],
            "discovered_news_tickers": news_discovered,
        }

    def revise_dynamic_watchlist(
        self,
        opportunities: List[Dict[str, Any]],
        portfolio_state: Optional[Dict[str, Any]] = None,
        cfg: Optional[AutoPilotConfig] = None,
    ) -> Dict[str, Any]:
        """
        Score scanned opportunities, promote strong/liquid setups, and prune/cool down
        chronically weak or illiquid symbols while preserving core benchmarks and open positions.
        """
        cfg = cfg or self.get_config()
        if not getattr(cfg, "enable_dynamic_watchlist", True):
            return {"enabled": False, "revised": False}

        dw = load_dynamic_watchlist(self.dynamic_watchlist_path)
        stats = dw.get("ticker_stats") or {}
        open_syms = {
            str(p.get("symbol") or "").upper()
            for p in (portfolio_state or {}).get("positions", [])
            if p.get("symbol")
        }
        protected = set(CORE_BENCHMARK_SYMBOLS) | open_syms | set(_load_external_watchlist_symbols())

        scored_longs: List[Tuple[float, str]] = []
        scored_shorts: List[Tuple[float, str]] = []
        pruned: List[str] = []

        for op in opportunities:
            sym = str(op.get("ticker") or "").upper()
            if not sym or op.get("is_leveraged_etf"):
                continue
            bias = str(op.get("bias") or "LONG").upper()
            mom = int(op.get("momentum_score", 50) or 50)
            avg_vol = float(op.get("avg_volume", 0.0) or 0.0)
            mc_ev = float(op.get("mc_expected_pnl_usd", op.get("expected_pnl_usd", 0.0)) or 0.0)
            trend = str(op.get("trend") or "NEUTRAL").upper()

            st_row = stats.get(sym) or {"misses": 0}
            is_healthy = avg_vol >= 400_000 and (
                (bias == "LONG" and mom >= 40 and trend != "DOWNTREND")
                or (bias == "SHORT" and mom <= 60 and trend not in ("UPTREND", "BULLISH_BREAKOUT"))
            )
            if is_healthy or mc_ev > 0:
                st_row["misses"] = 0
            else:
                st_row["misses"] = int(st_row.get("misses", 0)) + 1
            st_row["last_momentum"] = mom
            st_row["last_mc_ev_usd"] = round(mc_ev, 2)
            stats[sym] = st_row

            if st_row["misses"] >= 4 and sym not in protected:
                pruned.append(sym)
                continue

            rank_score = (mom if bias == "LONG" else (100 - mom)) + (mc_ev / 250.0)
            if bias == "SHORT":
                scored_shorts.append((rank_score, sym))
            else:
                scored_longs.append((rank_score, sym))

        scored_longs.sort(key=lambda x: x[0], reverse=True)
        scored_shorts.sort(key=lambda x: x[0], reverse=True)

        max_longs = max(15, int(getattr(cfg, "watchlist_max_long_candidates", 45) or 45))
        max_shorts = max(8, int(getattr(cfg, "watchlist_max_short_candidates", 18) or 18))

        new_longs = list(dict.fromkeys(
            list(CORE_BENCHMARK_SYMBOLS)
            + [s for _, s in scored_longs]
            + [s for s in (dw.get("longs") or []) if s not in pruned]
            + list(DEFAULT_LONG_CANDIDATES)
        ))[:max_longs]

        new_shorts = list(dict.fromkeys(
            [s for _, s in scored_shorts]
            + [s for s in (dw.get("shorts") or []) if s not in pruned]
            + list(DEFAULT_SHORT_CANDIDATES)
        ))[:max_shorts]

        dw["longs"] = new_longs
        dw["shorts"] = new_shorts
        dw["ticker_stats"] = stats
        dw["last_revision_et"] = datetime.datetime.now(ZoneInfo("America/New_York")).isoformat()
        save_dynamic_watchlist(dw, self.dynamic_watchlist_path)

        return {
            "enabled": True,
            "revised": True,
            "long_count": len(new_longs),
            "short_count": len(new_shorts),
            "pruned": pruned,
        }

    def get_config(self) -> AutoPilotConfig:
        return load_auto_pilot_config(self.config_path)

    def update_config(self, cfg: AutoPilotConfig) -> None:
        save_auto_pilot_config(cfg, self.config_path)

    def _sync_engine_leverage(self, cfg: AutoPilotConfig) -> None:
        """Apply configured leverage cap to PaperTradingEngine when leverage > 1.0x is enabled."""
        lev = float(getattr(cfg, "max_leverage_ratio", 1.0) or 1.0)
        if lev > 1.0 and hasattr(self.engine, "set_leverage_rule"):
            self.engine.set_leverage_rule(lev)

    def analyze_invested_charts(
        self,
        portfolio_state: Optional[Dict[str, Any]] = None,
        cfg: Optional[AutoPilotConfig] = None,
        ohlcv_map: Optional[Dict[str, pd.DataFrame]] = None,
        persist_state: bool = True,
    ) -> Dict[str, Any]:
        """
        Batch-fetch intraday charts for all open positions and compute live technical signals,
        trailing profit locks, and potential gain/loss metrics in one low-latency pass.
        """
        cfg = cfg or self.get_config()
        state = portfolio_state or self.engine.load_portfolio()
        positions = list(state.get("positions", []))
        ap_state = migrate_auto_pilot_state(
            load_auto_pilot_state(self.state_path),
            open_positions=positions,
        )
        hwm = dict(ap_state.get("high_water_marks", {}))

        unique_syms = sorted({str(p.get("symbol") or "").strip().upper() for p in positions if p.get("symbol")})
        if ohlcv_map is None:
            ohlcv_map = batch_fetch_ohlcv(
                unique_syms,
                period=cfg.chart_period,
                interval=cfg.chart_interval,
            )

        chart_frames: Dict[str, pd.DataFrame] = {}
        chart_signals: Dict[str, Dict[str, Any]] = {}
        mc_pos_specs: List[Dict[str, Any]] = []
        for sym in unique_syms:
            raw_df = ohlcv_map.get(sym, pd.DataFrame())
            ind_df = compute_technical_indicators(raw_df)
            chart_frames[sym] = ind_df
            sig = summarize_chart_signal(ind_df, sym)
            chart_signals[sym] = sig
            if sig.get("available"):
                with _CACHE_LOCK:
                    _LAST_SIGNAL_CACHE[sym] = sig
            if not raw_df.empty and len(raw_df) >= 10:
                c_list = [float(x) for x in raw_df["Close"].dropna().tolist()][-60:]
                cal = calibrate_mc_params_from_closes(c_list, bias="LONG", momentum_score=sig["momentum_score"], rsi14=sig["rsi14"])
                mc_pos_specs.append({"symbol": sym, **cal})
                if len(c_list) >= 20 and self.gs_quant.is_available():
                    try:
                        gs_m = self.gs_quant.analyze_return_series(c_list)
                        sig["gs_sharpe"] = gs_m.get("sharpe_ratio", 0.0)
                        sig["gs_vol_pct"] = gs_m.get("annualized_vol_pct", 0.0)
                        sig["gs_max_dd_pct"] = gs_m.get("max_drawdown_pct", 0.0)
                    except Exception:
                        pass

        mc_pos_map: Dict[str, Dict[str, Any]] = {}
        if mc_pos_specs and cfg.enable_mc_decision_engine:
            mc_pos_map, _ = run_zero_latency_mc_batch(
                mc_pos_specs,
                horizon_days=cfg.mc_horizon_days,
                n_paths=cfg.mc_paths,
                stop_loss_pct=cfg.equity_stop_loss_pct,
                take_profit_pct=cfg.equity_take_profit_pct,
                min_win_prob_pct=cfg.mc_min_win_prob_pct,
                max_cvar_95_pct=cfg.mc_max_cvar_95_pct,
            )

        evaluations: List[Dict[str, Any]] = []
        for pos in positions:
            sym = str(pos.get("symbol") or "").strip().upper()
            try:
                sig = chart_signals.get(sym, {"ticker": sym, "available": False})
                ev = evaluate_position_risk_and_chart(pos, sig, cfg, hwm)
                mc_m = mc_pos_map.get(sym) or {}
                ev["mc_prob_profit_pct"] = mc_m.get("mc_prob_profit_pct", 50.0)
                ev["mc_expected_return_pct"] = mc_m.get("mc_expected_return_pct", 0.0)
                ev["mc_cvar_95_pct"] = mc_m.get("mc_cvar_95_pct", 0.0)
                ev["mc_verdict"] = mc_m.get("mc_verdict", "—")
                evaluations.append(ev)
            except Exception as exc:
                self._exclude_issue(
                    alert_type="POSITION_ANALYSIS_EXCLUDED",
                    step_name="chart/risk analysis",
                    exc=exc,
                    symbol=sym or "PORTFOLIO",
                    position_id=str(pos.get("position_id") or ""),
                )

        if persist_state:
            def _merge_invested_hwm(latest_state: Dict[str, Any]) -> None:
                merged_hwm = dict(latest_state.get("high_water_marks", {}))
                for k, v in hwm.items():
                    merged_hwm[k] = max(float(merged_hwm[k]), float(v)) if k in merged_hwm else float(v)
                latest_state["high_water_marks"] = merged_hwm

            self._mutate_state_atomic(_merge_invested_hwm, save_if_changed_only=True)

        return {
            "evaluations": evaluations,
            "chart_frames": chart_frames,
            "chart_signals": chart_signals,
            "high_water_marks": hwm,
        }

    def scan_opportunities(
        self,
        long_candidates: Optional[List[str]] = None,
        short_candidates: Optional[List[str]] = None,
        open_equity_symbols: Optional[set] = None,
        ohlcv_daily_map: Optional[Dict[str, pd.DataFrame]] = None,
        cfg: Optional[AutoPilotConfig] = None,
        persist_state: bool = True,
        now_et: Optional[datetime.datetime] = None,
    ) -> List[Dict[str, Any]]:
        """
        Concurrently screen long and short alpha candidates using one batched 6mo daily download,
        AlgoOpportunityScanner, technical momentum filters, and zero-latency vectorized Monte Carlo paths.
        """
        cfg = cfg or self.get_config()
        if long_candidates is None and short_candidates is None and ohlcv_daily_map is None and getattr(cfg, "enable_dynamic_watchlist", True):
            longs, shorts, _ = self.get_active_candidate_universe(cfg)
        else:
            longs = list(long_candidates or DEFAULT_LONG_CANDIDATES)
            shorts = list(short_candidates or DEFAULT_SHORT_CANDIDATES)
        if getattr(cfg, "enable_leveraged_etfs", False) and long_candidates is None:
            longs = list(dict.fromkeys(longs + DEFAULT_LEVERAGED_ETF_CANDIDATES))
        open_syms = open_equity_symbols or set()
        all_cands = sorted(set(longs + shorts))

        is_live_scan = ohlcv_daily_map is None
        if ohlcv_daily_map is None:
            ohlcv_daily_map = batch_fetch_ohlcv(all_cands, period="6mo", interval="1d", ttl_seconds=60.0)

        intraday_map: Dict[str, pd.DataFrame] = {}
        dts_bridge = DayTraderSkillBridge() if getattr(cfg, "enable_day_trading_mode", False) else None
        if getattr(cfg, "enable_day_trading_mode", False) and is_live_scan:
            intraday_map = batch_fetch_ohlcv(all_cands, period="2d", interval="5m", ttl_seconds=15.0)

        spy_df = ohlcv_daily_map.get("SPY", pd.DataFrame())
        spy_closes = (
            [float(x) for x in spy_df["Close"].dropna().tolist()][-90:]
            if not spy_df.empty and "Close" in spy_df.columns
            else None
        )
        macro_sigs: Dict[str, Dict[str, Any]] = {}
        for idx_sym in ("SPY", "QQQ", "IWM"):
            idx_df = ohlcv_daily_map.get(idx_sym)
            if isinstance(idx_df, pd.DataFrame) and len(idx_df) >= 20:
                idx_sig = summarize_chart_signal(compute_technical_indicators(idx_df), idx_sym)
                macro_sigs[idx_sym] = idx_sig
                with _CACHE_LOCK:
                    _LAST_SIGNAL_CACHE[idx_sym] = idx_sig
        self._last_macro_signals = macro_sigs

        news_signals_map: Dict[str, Dict[str, Any]] = {}
        if is_live_scan and getattr(cfg, "enable_news_due_diligence", True):
            try:
                from tools.google_news_scraper import get_cached_market_news_intel
                news_ttl = max(300.0, float(getattr(cfg, "news_cache_ttl_minutes", 15) or 15) * 60.0)
                n_intel = get_cached_market_news_intel(
                    known_universe=set(all_cands),
                    ttl_seconds=news_ttl,
                )
                news_signals_map = dict(n_intel.get("ticker_signals") or {})
            except Exception:
                news_signals_map = {}

        opportunities: List[Dict[str, Any]] = []
        mc_specs: List[Dict[str, Any]] = []
        mc_stats_update: Dict[str, Dict[str, Any]] = {}
        for sym in all_cands:
            df = ohlcv_daily_map.get(sym, pd.DataFrame())
            if df.empty or len(df) < 20:
                continue
            closes = [float(x) for x in df["Close"].dropna().tolist()][-90:]
            if len(closes) < 20:
                continue

            scan_res = self.scanner.scan_ticker(sym, prices=closes, allow_synthetic=False)
            gs_metrics: Dict[str, Any] = {}
            if self.gs_quant.is_available():
                try:
                    bench = spy_closes if (spy_closes and len(spy_closes) == len(closes) and sym != "SPY") else None
                    gs_metrics = self.gs_quant.analyze_return_series(closes, benchmark_closes=bench)
                except Exception:
                    gs_metrics = {}
            ind_1d = compute_technical_indicators(df)
            sig_1d = summarize_chart_signal(ind_1d, sym)
            df_5m = intraday_map.get(sym, pd.DataFrame()) if intraday_map else pd.DataFrame()
            if getattr(cfg, "enable_day_trading_mode", False) and not df_5m.empty and len(df_5m) >= 15:
                ind_df = compute_technical_indicators(df_5m)
                sig = summarize_chart_signal(ind_df, sym)
                orb_status = "waiting"
                if dts_bridge and dts_bridge.is_available():
                    orb_res = dts_bridge.evaluate_intraday_entry_from_df(
                        sym,
                        df_5m,
                        setup="orb",
                        or_minutes=15,
                        interval="5m",
                        now_utc=now_et,
                    )
                    orb_status = str(orb_res.get("status") or "waiting")
            else:
                ind_df = ind_1d
                sig = sig_1d
                orb_status = "n/a"

            if sig.get("available"):
                with _CACHE_LOCK:
                    _LAST_SIGNAL_CACHE[sym] = sig

            bias = "SHORT" if (sym in shorts and sym not in longs) else "LONG"
            avg_vol = float(df["Volume"].dropna().tail(20).mean()) if "Volume" in df.columns and not df["Volume"].dropna().empty else 1_000_000.0
            cal = calibrate_mc_params_from_closes(
                closes,
                bias=bias,
                momentum_score=sig["momentum_score"],
                rsi14=sig["rsi14"],
                avg_volume=avg_vol,
                trend=sig["trend"],
            )
            cal["atr14"] = float(sig.get("atr14", 0.0) or 0.0)
            cal["gs_beta"] = gs_metrics.get("beta_vs_benchmark")
            mc_stats_update[sym] = cal
            mc_specs.append({"symbol": sym, **cal})

            opportunities.append({
                "ticker": sym,
                "bias": bias,
                "already_open": sym in open_syms,
                "is_leveraged_etf": sym in DEFAULT_LEVERAGED_ETF_CANDIDATES,
                "orb_status": orb_status,
                "spot_price": sig["last_close"] if (getattr(cfg, "enable_day_trading_mode", False) and sig.get("last_close", 0.0) > 0) else scan_res["spot_price"],
                "avg_volume": avg_vol,
                "committee_verdict": scan_res["committee_verdict"],
                "pop_cf_pct": scan_res["pop_cf_pct"],
                "expected_pnl_usd": scan_res["expected_pnl_usd"],
                "half_kelly_pct": scan_res["half_kelly_allocation_pct"],
                "cf_var_99_pct": scan_res["cf_var_99_daily_pct"],
                "rsi14": sig["rsi14"],
                "trend": sig["trend"],
                "daily_trend": sig_1d["trend"],
                "momentum_score": sig["momentum_score"],
                "rvol": sig["rvol"],
                "vwap20": sig.get("vwap20", 0.0),
                "atr14": sig.get("atr14", 0.0),
                "support_20": sig.get("support_20", 0.0),
                "resistance_20": sig.get("resistance_20", 0.0),
                "bb_position_pct": sig.get("bb_position_pct", 50.0),
                "gs_sharpe": float(gs_metrics.get("sharpe_ratio", 0.0) or 0.0),
                "gs_vol_pct": float(gs_metrics.get("annualized_vol_pct", 0.0) or 0.0),
                "gs_max_dd_pct": float(gs_metrics.get("max_drawdown_pct", 0.0) or 0.0),
                "gs_var_95_pct": float(gs_metrics.get("var_95_daily_pct", 0.0) or 0.0),
                "gs_beta": gs_metrics.get("beta_vs_benchmark"),
                "gs_engine": gs_metrics.get("engine_tag", "UNAVAILABLE"),
                "news_count": int((news_signals_map.get(sym) or {}).get("news_count", 0) or 0),
                "news_sentiment": float((news_signals_map.get(sym) or {}).get("news_sentiment", 0.0) or 0.0),
                "news_bias": str((news_signals_map.get(sym) or {}).get("news_bias") or "NEUTRAL_NEWS"),
                "news_catalysts": list((news_signals_map.get(sym) or {}).get("catalysts") or []),
                "news_headlines": list((news_signals_map.get(sym) or {}).get("headlines") or []),
                "rationale": scan_res["rationale"],
            })

        mc_map: Dict[str, Dict[str, Any]] = {}
        if mc_specs and cfg.enable_mc_decision_engine:
            eff_sl = float(getattr(cfg, "intraday_stop_loss_pct", 4.0)) if getattr(cfg, "enable_day_trading_mode", False) else float(cfg.equity_stop_loss_pct)
            eff_tp = float(getattr(cfg, "intraday_take_profit_pct", 10.0)) if getattr(cfg, "enable_day_trading_mode", False) else float(cfg.equity_take_profit_pct)
            eff_h = 5 if getattr(cfg, "enable_day_trading_mode", False) else int(cfg.mc_horizon_days)
            mc_map, _ = run_zero_latency_mc_batch(
                mc_specs,
                horizon_days=eff_h,
                n_paths=cfg.mc_paths,
                stop_loss_pct=eff_sl,
                take_profit_pct=eff_tp,
                min_win_prob_pct=cfg.mc_min_win_prob_pct,
                max_cvar_95_pct=cfg.mc_max_cvar_95_pct,
            )

        for op in opportunities:
            m = mc_map.get(op["ticker"]) or {}
            op["mc_prob_profit_pct"] = m.get("mc_prob_profit_pct", op["pop_cf_pct"])
            op["mc_expected_return_pct"] = m.get("mc_expected_return_pct", 0.0)
            op["mc_expected_pnl_usd"] = m.get("mc_expected_pnl_usd", op["expected_pnl_usd"])
            op["mc_var_95_pct"] = m.get("mc_var_95_pct", -op["cf_var_99_pct"])
            op["mc_cvar_95_pct"] = m.get("mc_cvar_95_pct", -op["cf_var_99_pct"])
            op["mc_sharpe_est"] = m.get("mc_sharpe_est", 0.0)
            op["mc_kelly_pct"] = m.get("mc_kelly_pct", op["half_kelly_pct"])
            op["mc_verdict"] = m.get("mc_verdict", "MC_DISABLED")
            op["mc_compute_ms"] = m.get("mc_compute_ms", 0.0)

        if mc_stats_update and persist_state:
            def _merge_mc_cache(st: Dict[str, Any]) -> None:
                cache = dict(st.get("mc_stats_cache") or {})
                cache.update(mc_stats_update)
                st["mc_stats_cache"] = cache

            self._mutate_state_atomic(_merge_mc_cache)

        opportunities.sort(
            key=lambda x: (
                1 if str(x.get("mc_verdict", "")).startswith("MC_STRONG_") else (1 if str(x.get("mc_verdict", "")) in ("MC_BUY", "MC_SELL_SHORT") else 0),
                1 if x["committee_verdict"] == "APPROVED" else 0,
                float(x.get("mc_sharpe_est", 0.0)),
                float(x.get("mc_expected_pnl_usd", x["expected_pnl_usd"])),
            ),
            reverse=True,
        )
        return opportunities

    def _score_cached_candidates_zero_latency(
        self,
        live_spots: Dict[str, float],
        open_equity_symbols: set,
        cfg: AutoPilotConfig,
        ap_state: Dict[str, Any],
    ) -> Tuple[List[Dict[str, Any]], float]:
        """Score cached universe candidates using ONLY live spots in <2ms (zero network OHLCV fetch)."""
        cache = ap_state.get("mc_stats_cache") or {}
        if not cache or not live_spots:
            return [], 0.0

        specs: List[Dict[str, Any]] = []
        meta_by_sym: Dict[str, Dict[str, Any]] = {}
        for sym, cal in cache.items():
            sym_u = str(sym).upper()
            spot = float(live_spots.get(sym_u) or 0.0)
            if spot <= 0 or sym_u in open_equity_symbols:
                continue
            anchor = float(cal.get("anchor_price") or spot)
            # Subtle intraday dislocation adjustment bounded to +/-2.5 bps/day so drift stays realistic
            intraday_shift = float(np.clip((spot - anchor) / max(anchor, 1e-4), -0.05, 0.05))
            bias = str(cal.get("bias", "LONG")).upper()
            mu_adj = float(cal.get("mu_daily", 0.0003)) + (0.005 * intraday_shift)
            spec = {
                "symbol": sym_u,
                "mu_daily": float(np.clip(mu_adj, -0.008, 0.008)),
                "sigma_daily": float(cal.get("sigma_daily", 0.018)),
                "skewness": float(cal.get("skewness", 0.0)),
                "bias": bias,
            }
            specs.append(spec)
            meta_by_sym[sym_u] = {**cal, "spot_price": round(spot, 2), "bias": bias}

        if not specs:
            return [], 0.0

        mc_map, mc_ms = run_zero_latency_mc_batch(
            specs,
            horizon_days=cfg.mc_horizon_days,
            n_paths=cfg.mc_paths,
            stop_loss_pct=cfg.equity_stop_loss_pct,
            take_profit_pct=cfg.equity_take_profit_pct,
            min_win_prob_pct=cfg.mc_min_win_prob_pct,
            max_cvar_95_pct=cfg.mc_max_cvar_95_pct,
        )

        out: List[Dict[str, Any]] = []
        for sym_u, m in mc_map.items():
            c = meta_by_sym[sym_u]
            out.append({
                "ticker": sym_u,
                "bias": c["bias"],
                "already_open": False,
                "spot_price": c["spot_price"],
                "avg_volume": float(c.get("avg_volume") or 1_000_000.0),
                "atr14": float(c.get("atr14") or 0.0),
                "gs_beta": c.get("gs_beta"),
                "committee_verdict": "APPROVED" if m["mc_verdict"] in ("MC_STRONG_BUY", "MC_BUY", "MC_STRONG_SHORT", "MC_SELL_SHORT") else "REJECTED",
                "pop_cf_pct": m["mc_prob_profit_pct"],
                "expected_pnl_usd": m["mc_expected_pnl_usd"],
                "half_kelly_pct": m["mc_kelly_pct"],
                "cf_var_99_pct": abs(m["mc_cvar_95_pct"]),
                "rsi14": float(c.get("rsi14", 50.0)),
                "trend": str(c.get("trend") or "NEUTRAL").upper(),
                "momentum_score": int(c.get("momentum_score", 50)),
                "rationale": f"Zero-Latency MC ({m['mc_paths']} paths @ {mc_ms:.2f}ms): Win={m['mc_prob_profit_pct']:.1f}%, EV=${m['mc_expected_pnl_usd']:+,.0f}, Sharpe={m['mc_sharpe_est']:.2f}",
                **m,
            })

        out.sort(
            key=lambda x: (
                1 if str(x.get("mc_verdict", "")).startswith("MC_STRONG_") else 0,
                float(x.get("mc_sharpe_est", 0.0)),
                float(x.get("mc_expected_pnl_usd", 0.0)),
            ),
            reverse=True,
        )
        return out, mc_ms

    @staticmethod
    def _audit_opportunities(
        opportunities: List[Dict[str, Any]],
        cfg: AutoPilotConfig,
        ai_committee: Optional[Dict[str, Any]] = None,
        cand_ai_map: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[Tuple[Dict[str, Any], Dict[str, Any]]], List[Dict[str, Any]]]:
        """Audit candidate opportunities against quantitative, technical, and AI Committee rules."""
        eligible_pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        all_audits: List[Dict[str, Any]] = []
        for op in opportunities:
            audit = audit_candidate_reasoning(
                op=op,
                cfg=cfg,
                ai_committee=ai_committee,
                cand_ai_map=cand_ai_map,
            )
            all_audits.append(audit)
            if audit["eligible"]:
                eligible_pairs.append((op, audit))
        return eligible_pairs, all_audits

    def _execute_mc_auto_deploy(
        self,
        pf_state: Dict[str, Any],
        opportunities: List[Dict[str, Any]],
        cfg: AutoPilotConfig,
        allow_exec: bool,
        eff_after_hours: bool,
        cand_ai_map: Optional[Dict[str, Any]] = None,
        quotes_override: Optional[Dict[str, float]] = None,
        ai_committee: Optional[Dict[str, Any]] = None,
        precomputed_audits: Optional[List[Tuple[Dict[str, Any], Dict[str, Any]]]] = None,
        ap_state: Optional[Dict[str, Any]] = None,
        circuit_breaker_state: Optional[Dict[str, Any]] = None,
        now_et: Optional[datetime.datetime] = None,
        regime_override: Optional[Dict[str, Any]] = None,
        macro_signals: Optional[Dict[str, Dict[str, Any]]] = None,
        allow_alpaca_mirror: Optional[bool] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        """Evaluate MC + Committee rules and execute top market entry if deployable cash/margin permits."""
        acts, pf_state = self._execute_mc_auto_deploy_batch(
            pf_state=pf_state,
            opportunities=opportunities,
            cfg=cfg,
            allow_exec=allow_exec,
            eff_after_hours=eff_after_hours,
            cand_ai_map=cand_ai_map,
            quotes_override=quotes_override,
            ai_committee=ai_committee,
            precomputed_audits=precomputed_audits,
            max_entries=1,
            ap_state=ap_state,
            circuit_breaker_state=circuit_breaker_state,
            now_et=now_et,
            regime_override=regime_override,
            macro_signals=macro_signals,
            allow_alpaca_mirror=allow_alpaca_mirror,
        )
        return (acts[0] if acts else None), pf_state

    def _execute_mc_auto_deploy_batch(
        self,
        pf_state: Dict[str, Any],
        opportunities: List[Dict[str, Any]],
        cfg: AutoPilotConfig,
        allow_exec: bool,
        eff_after_hours: bool,
        cand_ai_map: Optional[Dict[str, Any]] = None,
        quotes_override: Optional[Dict[str, float]] = None,
        ai_committee: Optional[Dict[str, Any]] = None,
        precomputed_audits: Optional[List[Tuple[Dict[str, Any], Dict[str, Any]]]] = None,
        max_entries: Optional[int] = None,
        ap_state: Optional[Dict[str, Any]] = None,
        circuit_breaker_state: Optional[Dict[str, Any]] = None,
        now_et: Optional[datetime.datetime] = None,
        regime_override: Optional[Dict[str, Any]] = None,
        macro_signals: Optional[Dict[str, Dict[str, Any]]] = None,
        allow_alpaca_mirror: Optional[bool] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Execute up to max_entries eligible equity/leveraged-ETF setups using cash or margin buying power."""
        if not (allow_exec and cfg.auto_deploy_cash):
            return [], pf_state

        eff_now_et = (now_et or datetime.datetime.now(ZoneInfo("America/New_York"))).astimezone(ZoneInfo("America/New_York"))
        desk_cfg = self.get_desk_v2_config()
        risk_engine = self.get_risk_budget_engine()

        # Hard EOD entry cutoff (15:25 ET) and intraday circuit-breaker halt block all new entries
        eod_blocked, eod_reason = is_eod_entry_cutoff_active(
            now_et=eff_now_et,
            cutoff_hhmm=desk_cfg.eod_entry_cutoff_et,
            allow_after_hours=eff_after_hours,
        )
        if eod_blocked:
            record_blocked_trade(
                {
                    "symbol": "PORTFOLIO",
                    "side": "ENTRY",
                    "signal_source": "Meridian Auto-Pilot",
                    "rule": "EOD_ENTRY_CUTOFF",
                    "rejection_reason": eod_reason,
                    "action": "BLOCKED",
                },
                log_path=self.blocked_trades_log_path,
            )
            return [{"action": "EOD_ENTRY_CUTOFF_BLOCK", "symbol": "PORTFOLIO", "qty": 0, "ok": False, "msg": eod_reason}], pf_state

        if circuit_breaker_state and circuit_breaker_state.get("tripped"):
            halt_msg = "; ".join(circuit_breaker_state.get("triggers") or ["Intraday circuit breaker active."])
            record_blocked_trade(
                {
                    "symbol": "PORTFOLIO",
                    "side": "ENTRY",
                    "signal_source": "Meridian Auto-Pilot",
                    "rule": "INTRADAY_CIRCUIT_BREAKER",
                    "rejection_reason": halt_msg,
                    "action": "BLOCKED",
                },
                log_path=self.blocked_trades_log_path,
            )
            return [{"action": "CIRCUIT_BREAKER_HALT", "symbol": "PORTFOLIO", "qty": 0, "ok": False, "msg": halt_msg}], pf_state

        if precomputed_audits is not None:
            eligible_pairs = precomputed_audits
        else:
            eligible_pairs, _ = self._audit_opportunities(
                opportunities=opportunities,
                cfg=cfg,
                ai_committee=ai_committee,
                cand_ai_map=cand_ai_map,
            )

        if not eligible_pairs:
            return [], pf_state

        entry_cap = max(1, int(max_entries if max_entries is not None else getattr(cfg, "max_new_entries_per_cycle", 2)))
        max_pos = int(getattr(cfg, "max_open_positions", 24))
        allow_margin = float(getattr(cfg, "max_leverage_ratio", 1.0) or 1.0) > 1.0
        is_day_trade = bool(getattr(cfg, "enable_day_trading_mode", False))
        eff_macro = macro_signals if macro_signals is not None else self._last_macro_signals
        eff_regime_override = regime_override
        if (
            eff_regime_override is None
            and bool(getattr(cfg, "enable_leveraged_etfs", False))
            and float(getattr(cfg, "max_leverage_ratio", 1.0) or 1.0) >= 2.0
        ):
            eff_regime_override = {"approved": True, "reason": "Explicit leveraged-ETF margin configuration"}

        today_str = eff_now_et.date().isoformat()
        daily_entries_root = (ap_state or {}).setdefault("symbol_daily_entries", {})
        today_entries_map = daily_entries_root.setdefault(today_str, {})
        actions_out: List[Dict[str, Any]] = []
        opened_count = 0

        for pick, pick_audit in eligible_pairs:
            if opened_count >= entry_cap:
                break
            if len(pf_state.get("positions", [])) >= max_pos:
                break

            cash = float(pf_state.get("cash_balance", 0.0) or 0.0)
            reserved = float(pf_state.get("reserved_cash", 0.0) or 0.0)
            default_bp = max(0.0, cash - reserved)
            buying_power = float(pf_state.get("buying_power", default_bp) or 0.0)
            total_eq = float(pf_state.get("total_equity", 1_000_000.0) or 1_000_000.0)
            eff_cash_reserve = max(
                float(cfg.cash_reserve_usd),
                total_eq * float(getattr(cfg, "cash_reserve_pct", 0.10) or 0.10),
            )
            avail_bp_after_reserve = buying_power - eff_cash_reserve
            if buying_power <= (eff_cash_reserve + cfg.min_deploy_buffer_usd):
                break

            px = float(pick.get("spot_price") or 0.0)
            if px <= 0:
                continue

            exec_side = "SELL" if str(pick.get("bias", "LONG")).upper() == "SHORT" else "BUY"
            atr14 = float(pick.get("atr14") or 0.0)
            atr_bands: Optional[Dict[str, float]] = None

            if is_day_trade and desk_cfg.enable_vol_targeted_sizing and atr14 > 0:
                atr_bands = compute_atr_exit_bands(entry_price=px, atr14=atr14, side=exec_side)
                eff_sl_pct = atr_bands["stop_loss_pct"]
                eff_tp_pct = atr_bands["take_profit_pct"]
                eff_dd_pct = atr_bands["trailing_drawdown_pct"]
                sl_px = atr_bands["stop_loss_price"]
                tp_px = atr_bands["take_profit_price"]
            else:
                eff_sl_pct = float(getattr(cfg, "intraday_stop_loss_pct", 4.0)) if is_day_trade else float(cfg.equity_stop_loss_pct)
                eff_tp_pct = float(getattr(cfg, "intraday_take_profit_pct", 10.0)) if is_day_trade else float(cfg.equity_take_profit_pct)
                eff_dd_pct = float(getattr(cfg, "intraday_trailing_drawdown_pct", 1.5)) if is_day_trade else float(cfg.trailing_drawdown_pct)
                if exec_side == "BUY":
                    sl_px = round(px * (1.0 - abs(eff_sl_pct) / 100.0), 2)
                    tp_px = round(px * (1.0 + abs(eff_tp_pct) / 100.0), 2)
                else:
                    sl_px = round(px * (1.0 + abs(eff_sl_pct) / 100.0), 2)
                    tp_px = round(px * (1.0 - abs(eff_tp_pct) / 100.0), 2)

            if is_day_trade:
                strat_label = "Day-Trade ORB Leveraged" if pick.get("is_leveraged_etf") else "Day-Trade Intraday Momentum"
            else:
                strat_label = "Zero-Latency MC Auto-Pilot" if cfg.enable_mc_decision_engine else "Integrated Auto-Pilot Alpha"

            # Scale min order floor cleanly for smaller NAV accounts when Desk V2 sizing caps single names at 8%
            eff_min_order = (
                min(float(cfg.min_order_usd), max(250.0, total_eq * 0.01))
                if desk_cfg.enable_vol_targeted_sizing
                else float(cfg.min_order_usd)
            )
            limit_info = compute_ticker_risk_adjusted_limit(pick, cfg)
            ticker_eq_cap_pct = float(limit_info["equity_limit_pct"])
            max_deploy_budget = min(avail_bp_after_reserve, total_eq * ticker_eq_cap_pct)
            if max_deploy_budget < eff_min_order:
                break

            sizing_stop_px = sl_px
            if (not is_day_trade) and atr14 > 0:
                atr_stop_d = max(atr14 * float(desk_cfg.atr_stop_multiplier), px * float(desk_cfg.min_stop_distance_pct))
                sizing_stop_px = round(px + atr_stop_d, 2) if exec_side == "SELL" else round(max(0.01, px - atr_stop_d), 2)

            cand_signal_source = "day-trader-skill ORB" if is_day_trade else "Meridian Auto-Pilot"
            cand_horizon = "intraday" if is_day_trade else "swing"
            beta_ovr = {pick["ticker"]: float(pick["gs_beta"])} if pick.get("gs_beta") is not None else None
            risk_eval = risk_engine.evaluate_entry(
                symbol=pick["ticker"],
                side=exec_side,
                entry_price=px,
                stop_price=sizing_stop_px,
                atr14=atr14,
                avg_volume=float(pick.get("avg_volume") or 1_000_000.0),
                positions=pf_state.get("positions", []),
                equity_usd=total_eq,
                available_buying_power=avail_bp_after_reserve,
                signal_source=cand_signal_source,
                beta_overrides=beta_ovr,
                macro_signals=eff_macro,
                regime_override=eff_regime_override,
                circuit_breaker_state=circuit_breaker_state,
                daily_symbol_entries=today_entries_map,
                now_et=eff_now_et,
                allow_after_hours=eff_after_hours,
                allow_sector_scale_down=True,
                min_order_usd=eff_min_order,
            )
            if not risk_eval["allowed"]:
                actions_out.append({
                    "action": f"RISK_BLOCK_{risk_eval['rule']}",
                    "symbol": pick["ticker"],
                    "qty": 0,
                    "price": px,
                    "rule": risk_eval["rule"],
                    "ok": False,
                    "msg": risk_eval["rejection_reason"],
                })
                continue

            if desk_cfg.enable_vol_targeted_sizing:
                qty = int(risk_eval["shares"])
            else:
                kelly_frac = max(0.02, min(ticker_eq_cap_pct, float(pick.get("mc_kelly_pct", pick.get("half_kelly_pct", 10.0)) or 10.0) / 100.0))
                kelly_budget = total_eq * kelly_frac
                deploy_budget = min(max_deploy_budget, max(eff_min_order, kelly_budget))
                qty = min(int(deploy_budget // px), int(risk_eval["shares"]))
            if qty < 1:
                continue

            dts_meta: Dict[str, Any] = {"status": "DISABLED", "bypass_applied": False}
            if getattr(cfg, "enforce_day_trader_skill", True):
                dts = DayTraderSkillBridge()
                if dts.is_available():
                    dts_res = dts.plan_and_size_trade(
                        symbol=pick["ticker"],
                        entry_price=px,
                        stop_loss_price=sl_px,
                        take_profit_price=tp_px,
                        equity_usd=total_eq,
                        cash_usd=cash,
                        side=exec_side,
                        max_risk_per_trade_pct=float(getattr(cfg, "day_trader_max_risk_per_trade_pct", 2.0)),
                        max_position_pct=max(20.0, float(cfg.max_deploy_equity_pct) * 100.0 + 5.0),
                        min_reward_risk=float(getattr(cfg, "day_trader_min_rr", 1.5)),
                        enforce_entry_window=not bool(eff_after_hours),
                        existing_positions=pf_state.get("positions", []),
                        now_utc=eff_now_et,
                        allow_margin=allow_margin,
                        buying_power_usd=buying_power,
                    )
                    dts_meta = {
                        "status": dts_res.get("status"),
                        "passed": dts_res.get("passed"),
                        "reward_risk_ratio": dts_res.get("reward_risk_ratio"),
                        "recommended_shares": dts_res.get("recommended_shares"),
                        "max_loss_usd": dts_res.get("max_loss_usd"),
                        "reasons": dts_res.get("reasons", []),
                        "bypass_applied": False,
                    }
                    if not dts_res.get("passed"):
                        bypass_ok, bypass_reason = _can_bypass_day_trader_block(
                            dts_res=dts_res,
                            audit=pick_audit,
                            deploy_budget=qty * px,
                            total_eq=total_eq,
                            buying_power=buying_power,
                            cfg=cfg,
                        )
                        if not bypass_ok:
                            actions_out.append({
                                "action": "DAY_TRADER_SKILL_BLOCK",
                                "symbol": pick["ticker"],
                                "qty": 0,
                                "price": px,
                                "mc_verdict": pick.get("mc_verdict"),
                                "mc_compute_ms": pick.get("mc_compute_ms", 0.0),
                                "day_trader_skill": dts_meta,
                                "reasoning_audit": pick_audit,
                                "ok": False,
                                "msg": f"Blocked by day-trader-skill ({'; '.join(dts_res.get('reasons') or ['Risk limit'])}). Bypass denied: {bypass_reason}",
                            })
                            continue
                        dts_meta["status"] = "BYPASSED_SOLID_REASONING"
                        dts_meta["bypass_applied"] = True
                        dts_meta["bypass_reason"] = bypass_reason
                        dts_meta["original_block_reasons"] = list(dts_res.get("reasons") or [])
                    else:
                        rec_qty = int(dts_res.get("recommended_shares") or 0)
                        if rec_qty >= 1:
                            qty = min(qty, rec_qty)

            thesis_str = (
                f"AutoPilot {pick.get('mc_verdict', 'APPROVED')} (MC Win={pick.get('mc_prob_profit_pct', pick.get('pop_cf_pct'))}%, "
                f"MC EV=${pick.get('mc_expected_pnl_usd', pick.get('expected_pnl_usd')):,.2f}, CVaR95={pick.get('mc_cvar_95_pct', 0):.1f}%, "
                f"Sharpe={pick.get('mc_sharpe_est', 0):.2f}, Trend={pick_audit.get('trend')}, Mom={pick_audit.get('momentum_score')}, "
                f"ORB={pick.get('orb_status', 'n/a')}, DTS={dts_meta.get('status')} R:R={dts_meta.get('reward_risk_ratio', 'N/A')})"
            )

            if desk_cfg.is_sleeve_shadow(cand_signal_source):
                shadow_eng = ShadowSleeveEngine(config=desk_cfg, shadow_log_path=self.shadow_trades_log_path)
                shadow_rec = shadow_eng.log_hypothetical_entry(
                    symbol=pick["ticker"],
                    side=exec_side,
                    quantity=qty,
                    price=px,
                    signal_source=cand_signal_source,
                    horizon=cand_horizon,
                    stop_loss_price=sl_px,
                    take_profit_price=tp_px,
                    avg_volume=float(pick.get("avg_volume") or 1_000_000.0),
                    strategy_type=strat_label,
                    thesis=thesis_str,
                    risk_eval={
                        "sector": (risk_eval.get("sector_check") or {}).get("sector"),
                        "projected_net_beta": (risk_eval.get("beta_check") or {}).get("projected_net_beta"),
                        "macro_regime": (risk_eval.get("macro_check") or {}).get("regime"),
                    },
                )
                opened_count += 1
                actions_out.append({
                    "action": "SHADOW_OPEN",
                    "symbol": pick["ticker"],
                    "asset_class": "Equities",
                    "strategy_type": strat_label,
                    "signal_source": cand_signal_source,
                    "horizon": cand_horizon,
                    "qty": qty,
                    "price": px,
                    "shadow_record": shadow_rec,
                    "ok": True,
                    "msg": f"SHADOW_OPEN logged for {pick['ticker']} ({cand_signal_source})",
                })
                continue

            action_name = "OPEN_SHORT" if exec_side == "SELL" else "OPEN_LONG"
            ok, msg, trade_rec = self.engine.execute_trade(
                symbol=pick["ticker"],
                asset_class="Equities",
                side=exec_side,
                quantity=qty,
                price=px,
                strategy_type=strat_label,
                signal_source=cand_signal_source,
                horizon=cand_horizon,
                stop_loss_price=sl_px,
                take_profit_price=tp_px,
                average_daily_volume=float(pick.get("avg_volume") or 1_000_000.0),
                queue_if_closed=not bool(eff_after_hours),
                current_time=eff_now_et,
                thesis=thesis_str,
                invalidation_condition=f"Stop-loss -{eff_sl_pct:.1f}% (${sl_px:,.2f}) or trailing lock -{eff_dd_pct:.1f}%.",
                review_date=(eff_now_et.date() + datetime.timedelta(days=14 if is_day_trade else 60)).isoformat(),
                enforce_journal_gate=True,
            )
            act_rec = {
                "action": action_name,
                "symbol": pick["ticker"],
                "asset_class": "Equities",
                "strategy_type": strat_label,
                "qty": qty,
                "price": px,
                "mc_verdict": pick.get("mc_verdict"),
                "mc_compute_ms": pick.get("mc_compute_ms", 0.0),
                "day_trader_skill": dts_meta,
                "reasoning_audit": pick_audit,
                "risk_budget": {
                    "sector": (risk_eval.get("sector_check") or {}).get("sector"),
                    "projected_net_beta": (risk_eval.get("beta_check") or {}).get("projected_net_beta"),
                    "macro_regime": (risk_eval.get("macro_check") or {}).get("regime"),
                },
                "atr_exit_bands": atr_bands,
                "ok": ok,
                "msg": msg,
            }
            if ok:
                opened_count += 1
                today_entries_map[pick["ticker"]] = int(today_entries_map.get(pick["ticker"], 0)) + 1
                pf_state = self.engine.mark_to_market(quotes=quotes_override, current_time=eff_now_et)
                should_mirror = (quotes_override is None) if allow_alpaca_mirror is None else bool(allow_alpaca_mirror)
                if (
                    should_mirror
                    and cfg.mirror_to_alpaca
                    and self._is_live_portfolio_engine()
                ):
                    ap_ok, ap_msg, ap_meta = self._mirror_open_to_alpaca_with_meta(
                        symbol=pick["ticker"],
                        side=exec_side,
                        spot_price=px,
                        stop_loss_price=sl_px,
                        take_profit_price=tp_px,
                        cfg=cfg,
                        quantity=int(qty),
                        trade_uuid=(trade_rec or {}).get("trade_uuid"),
                    )
                    act_rec["alpaca_mirror"] = {"ok": ap_ok, "msg": ap_msg, **ap_meta}
                    pos_id = str((trade_rec or {}).get("position_id") or "").strip()
                    if pos_id and ap_meta:
                        self.engine.update_position_broker_meta(pos_id, ap_meta)
            actions_out.append(act_rec)
        return actions_out, pf_state

    def _deploy_derivatives_setups(
        self,
        pf_state: Dict[str, Any],
        opportunities: List[Dict[str, Any]],
        cfg: AutoPilotConfig,
        allow_exec: bool,
        eff_after_hours: bool,
        quotes_override: Optional[Dict[str, float]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """
        Deploy excess cash/margin into APPROVED high-convexity Derivatives setups:
        1. Liquid Equity/Index Options (Calls on bullish momentum/ORB; Puts on bearish breakdowns).
        2. Liquid CME/COMEX/NYMEX Futures (when enable_futures_auto_deploy=True).
        """
        if not (allow_exec and cfg.auto_deploy_cash and getattr(cfg, "enable_derivatives_auto_deploy", False)):
            return [], pf_state
        if quotes_override is not None:
            # Skip live option-chain/futures network lookups during deterministic unit tests
            return [], pf_state

        max_pos = int(getattr(cfg, "max_open_positions", 24))
        if len(pf_state.get("positions", [])) >= max_pos:
            return [], pf_state

        actions_out: List[Dict[str, Any]] = []
        total_eq = float(pf_state.get("total_equity", 1_000_000.0) or 1_000_000.0)
        float(getattr(cfg, "derivatives_budget_pct", 0.05) or 0.05)

        # 1. Options Deployment (1 bullish/bearish high-convexity contract per cycle max)
        open_opt_keys = {
            (
                str((p.get("option_meta") or {}).get("underlying") or p.get("symbol") or "").upper(),
                str((p.get("option_meta") or {}).get("option_type") or "").lower(),
            )
            for p in pf_state.get("positions", [])
            if p.get("asset_class") == "Options"
        }

        opt_cands: List[Tuple[str, str, Dict[str, Any]]] = []
        for op in opportunities:
            sym = str(op.get("ticker") or "").upper()
            if not sym or op.get("is_leveraged_etf"):
                continue
            trend = str(op.get("trend") or "").upper()
            mom = int(op.get("momentum_score", 50) or 50)
            rsi = float(op.get("rsi14", 50.0) or 50.0)
            bias = str(op.get("bias") or "LONG").upper()
            if bias == "LONG" and trend in ("UPTREND", "BULLISH_BREAKOUT") and mom >= 70 and 40.0 <= rsi <= 72.0:
                if (sym, "call") not in open_opt_keys:
                    opt_cands.append((sym, "call", op))
            elif bias == "SHORT" and getattr(cfg, "allow_short_auto_deploy", False) and trend in ("DOWNTREND", "BEARISH_PULLBACK") and mom <= 30 and 20.0 <= rsi <= 60.0:
                if (sym, "put") not in open_opt_keys:
                    opt_cands.append((sym, "put", op))

        if opt_cands and len(pf_state.get("positions", [])) < max_pos:
            try:
                from agents.options_greek_agent import OptionsGreekStrategist
                from tools.multi_asset_data import MultiAssetDataEngine

                mad = MultiAssetDataEngine(cache_ttl_seconds=30)
                ogs = OptionsGreekStrategist()
                today = datetime.date.today()
                min_dte = max(
                    int(getattr(cfg, "options_min_dte", 7)),
                    int(getattr(cfg, "options_dte_exit", 10)) + 4,
                )
                max_dte = max(min_dte + 7, int(getattr(cfg, "options_max_dte", 35)))

                for sym, opt_type, op in opt_cands[:3]:
                    cash = float(pf_state.get("cash_balance", 0.0) or 0.0)
                    reserved = float(pf_state.get("reserved_cash", 0.0) or 0.0)
                    buying_power = float(pf_state.get("buying_power", max(0.0, cash - reserved)) or 0.0)
                    opt_limit_info = compute_ticker_risk_adjusted_limit(op, cfg)
                    opt_budget = min(buying_power - cfg.cash_reserve_usd, total_eq * float(opt_limit_info["derivatives_limit_pct"]))
                    if opt_budget < 1500.0:
                        break
                    try:
                        ch = mad.get_options_chain(sym)
                        exps = ch.get("available_expirations") or []
                        chosen_exp = None
                        for e in exps:
                            dte = (datetime.date.fromisoformat(e) - today).days
                            if min_dte <= dte <= max_dte:
                                chosen_exp = e
                                break
                        if not chosen_exp:
                            continue
                        if chosen_exp != ch.get("selected_expiration"):
                            ch = mad.get_options_chain(sym, expiration=chosen_exp)
                        spot = float(ch.get("underlying_price") or op.get("spot_price") or 0.0)
                        raw_contracts = ch.get("calls", []) if opt_type == "call" else ch.get("puts", [])
                        liquid = [
                            c for c in raw_contracts
                            if (c.get("open_interest") or 0) >= 100
                            and float(c.get("mid") or 0.0) >= 0.50
                            and (float(c.get("spread") or 0.0) / max(0.01, float(c.get("mid") or 1.0))) <= 0.18
                        ]
                        liquid.sort(key=lambda c: abs(float(c["strike"]) - spot))
                        dte = max(1, (datetime.date.fromisoformat(chosen_exp) - today).days)
                        picked_contract = None
                        picked_greeks = None
                        for c in liquid[:4]:
                            iv = max(0.15, float(c.get("implied_volatility") or 0.45))
                            an = ogs.analyze_contract(
                                underlying_ticker=sym,
                                spot_price=spot,
                                strike_price=float(c["strike"]),
                                time_to_expiry_years=dte / 365.0,
                                volatility=iv,
                                option_type=opt_type,
                                market_premium=float(c["mid"]),
                            )
                            gr = an["greeks"]
                            crit_flags = [rf for rf in (an.get("red_flags") or []) if rf.get("severity") == "CRITICAL"]
                            if not crit_flags and 0.35 <= abs(float(gr.get("delta", 0.0))) <= 0.65:
                                picked_contract = c
                                picked_greeks = an
                                break
                        if not picked_contract or not picked_greeks:
                            continue

                        mid_px = float(picked_contract["mid"])
                        contracts_qty = int(opt_budget // (mid_px * 100.0))
                        if contracts_qty < 1:
                            continue
                        contracts_qty = min(contracts_qty, 50)
                        sl_opt = round(mid_px * (1.0 - abs(cfg.options_stop_loss_pct) / 100.0), 2)
                        tp_opt = round(mid_px * (1.0 + abs(cfg.options_take_profit_pct) / 100.0), 2)
                        gr = picked_greeks["greeks"]
                        ok_opt, msg_opt, _ = self.engine.execute_trade(
                            symbol=sym,
                            asset_class="Options",
                            side="BUY",
                            quantity=contracts_qty,
                            price=mid_px,
                            multiplier=100.0,
                            strategy_type=f"Derivatives Convex {opt_type.title()}",
                            stop_loss_price=sl_opt,
                            take_profit_price=tp_opt,
                            routing_venue="CBOE",
                            queue_if_closed=not bool(eff_after_hours),
                            contract_symbol=picked_contract["contract_symbol"],
                            option_meta={
                                "underlying": sym,
                                "expiration": chosen_exp,
                                "option_type": opt_type,
                                "strike": float(picked_contract["strike"]),
                                "volatility": float(picked_contract.get("implied_volatility") or 0.45),
                                "dte_at_entry": dte,
                            },
                            thesis=(
                                f"AutoPilot Derivatives {picked_contract['contract_symbol']} ({dte} DTE, "
                                f"Delta={gr['delta']:+.2f}, Theta=${gr['theta_daily']:.2f}/d, "
                                f"5m Trend={op.get('trend')}, Mom={op.get('momentum_score')}, ORB={op.get('orb_status', 'n/a')})"
                            ),
                            invalidation_condition=f"Options stop -{cfg.options_stop_loss_pct:.0f}% (${sl_opt:.2f}) or DTE <= {cfg.options_dte_exit}.",
                            review_date=(today + datetime.timedelta(days=min(dte, 14))).isoformat(),
                            enforce_journal_gate=True,
                        )
                        act_opt = {
                            "action": "OPEN_OPTION",
                            "symbol": sym,
                            "contract_symbol": picked_contract["contract_symbol"],
                            "asset_class": "Options",
                            "qty": contracts_qty,
                            "price": mid_px,
                            "delta": gr["delta"],
                            "ok": ok_opt,
                            "msg": msg_opt,
                        }
                        if ok_opt:
                            pf_state = self.engine.mark_to_market(quotes=quotes_override)
                            if (
                                quotes_override is None
                                and cfg.mirror_to_alpaca
                                and self._is_live_portfolio_engine()
                            ):
                                ap_ok, ap_msg = self._mirror_option_open_to_alpaca(
                                    contract_symbol=picked_contract["contract_symbol"],
                                    side="BUY",
                                    mid_price=mid_px,
                                    cfg=cfg,
                                )
                                act_opt["alpaca_mirror"] = {"ok": ap_ok, "msg": ap_msg}
                        actions_out.append(act_opt)
                        if ok_opt:
                            break
                    except Exception:
                        continue
            except Exception:
                pass

        # 2. Futures Deployment (when enable_futures_auto_deploy=True)
        if getattr(cfg, "enable_futures_auto_deploy", False) and len(pf_state.get("positions", [])) < max_pos:
            try:
                from tools.multi_asset_data import ASSET_SPECIFICATIONS, MultiAssetDataEngine

                open_fut_syms = {
                    str(p.get("symbol") or "").upper()
                    for p in pf_state.get("positions", [])
                    if p.get("asset_class") == "Futures"
                }
                cand_futs = [f for f in DEFAULT_FUTURES_CANDIDATES if f not in open_fut_syms]
                if cand_futs:
                    mad = MultiAssetDataEngine(cache_ttl_seconds=30)
                    f_quotes = mad.get_futures_quotes(cand_futs, force_refresh=True)
                    f_5m = batch_fetch_ohlcv(cand_futs, period="2d", interval="5m", ttl_seconds=15.0)
                    f_1d = batch_fetch_ohlcv(cand_futs, period="6mo", interval="1d", ttl_seconds=60.0)

                    best_fut = None
                    best_score = -1.0
                    for fq in f_quotes:
                        sym = str(fq.get("symbol") or "").upper()
                        df5 = f_5m.get(sym, pd.DataFrame())
                        df1 = f_1d.get(sym, pd.DataFrame())
                        if df5.empty or df1.empty or len(df1) < 20:
                            continue
                        sig5 = summarize_chart_signal(compute_technical_indicators(df5), sym)
                        trend5 = str(sig5.get("trend") or "")
                        mom5 = int(sig5.get("momentum_score", 50))
                        rsi5 = float(sig5.get("rsi14", 50.0))
                        side = None
                        if trend5 in ("UPTREND", "BULLISH_BREAKOUT") and mom5 >= 75 and rsi5 <= 76.0:
                            side = "BUY"
                        elif getattr(cfg, "allow_short_auto_deploy", False) and trend5 in ("DOWNTREND", "BEARISH_PULLBACK") and mom5 <= 25 and rsi5 >= 24.0:
                            side = "SELL"
                        if not side:
                            continue

                        closes_1d = [float(x) for x in df1["Close"].dropna().tolist()][-90:]
                        cal = calibrate_mc_params_from_closes(
                            closes_1d,
                            bias="LONG" if side == "BUY" else "SHORT",
                            momentum_score=mom5,
                            rsi14=rsi5,
                            trend=trend5,
                        )
                        mc_res, _ = run_zero_latency_mc_batch(
                            [{"symbol": sym, **cal}],
                            horizon_days=5,
                            n_paths=1000,
                            stop_loss_pct=3.0,
                            take_profit_pct=7.5,
                            min_win_prob_pct=48.0,
                            max_cvar_95_pct=15.0,
                        )
                        m_info = mc_res.get(sym) or {}
                        ev_usd = float(m_info.get("mc_expected_pnl_usd", 0.0))
                        if ev_usd > 0 and (mom5 + ev_usd / 100.0) > best_score:
                            best_score = mom5 + ev_usd / 100.0
                            best_fut = (fq, side, sig5, m_info)

                    if best_fut:
                        fq, side, sig5, m_info = best_fut
                        sym = str(fq["symbol"]).upper()
                        spec = ASSET_SPECIFICATIONS.get(sym, {})
                        init_mgn = float(fq.get("initial_margin") or spec.get("initial_margin") or 10000.0)
                        maint_mgn = float(spec.get("maintenance_margin") or (init_mgn * 0.90))
                        mult = float(fq.get("multiplier") or spec.get("multiplier") or 1.0)
                        last_px = float(fq.get("last_price") or 0.0)
                        cash = float(pf_state.get("cash_balance", 0.0) or 0.0)
                        reserved = float(pf_state.get("reserved_cash", 0.0) or 0.0)
                        buying_power = float(pf_state.get("buying_power", max(0.0, cash - reserved)) or 0.0)
                        fut_op = {
                            "ticker": sym,
                            "spot_price": last_px,
                            "mc_cvar_95_pct": float(m_info.get("mc_cvar_95_pct", 10.0) or 10.0),
                            "mc_sharpe_est": float(m_info.get("mc_sharpe_est", 0.35) or 0.35),
                            "mc_prob_profit_pct": float(m_info.get("mc_prob_profit_pct", 55.0) or 55.0),
                            "avg_volume": 1_000_000.0,
                            "gs_vol_pct": float(cal.get("sigma_daily", 0.015)) * np.sqrt(252.0) * 100.0,
                        }
                        fut_limit_info = compute_ticker_risk_adjusted_limit(fut_op, cfg)
                        fut_budget = min(buying_power - cfg.cash_reserve_usd, total_eq * float(fut_limit_info["derivatives_limit_pct"]))
                        n_contracts = int(fut_budget // init_mgn)
                        n_contracts = max(0, min(n_contracts, 3))
                        if n_contracts >= 1 and last_px > 0:
                            lev = float(fq.get("leverage_ratio") or 10.0)
                            px_sl_pct = min(0.05, (abs(getattr(cfg, "futures_stop_loss_pct", 25.0)) / 100.0) / max(1.0, lev))
                            px_tp_pct = min(0.12, (abs(getattr(cfg, "futures_take_profit_pct", 60.0)) / 100.0) / max(1.0, lev))
                            sl_f = round(last_px * (1.0 - px_sl_pct if side == "BUY" else 1.0 + px_sl_pct), 2)
                            tp_f = round(last_px * (1.0 + px_tp_pct if side == "BUY" else 1.0 - px_tp_pct), 2)
                            ok_f, msg_f, _ = self.engine.execute_trade(
                                symbol=sym,
                                asset_class="Futures",
                                side=side,
                                quantity=n_contracts,
                                price=last_px,
                                multiplier=mult,
                                margin_per_unit=init_mgn,
                                maintenance_margin_per_unit=maint_mgn,
                                strategy_type=f"Leveraged Futures {side}",
                                stop_loss_price=sl_f,
                                take_profit_price=tp_f,
                                routing_venue=str(spec.get("exchange") or "CME"),
                                queue_if_closed=False,
                                thesis=(
                                    f"AutoPilot Leveraged Futures {side} {n_contracts}x {sym} ({fq.get('name', sym)}, "
                                    f"Lev={lev:.1f}x, 5m Trend={sig5['trend']}, Mom={sig5['momentum_score']}, "
                                    f"MC EV=${m_info.get('mc_expected_pnl_usd', 0):,.2f})"
                                ),
                                invalidation_condition=f"Futures margin stop -{getattr(cfg, 'futures_stop_loss_pct', 25.0):.0f}% (${sl_f:,.2f}).",
                                review_date=(datetime.date.today() + datetime.timedelta(days=7)).isoformat(),
                                enforce_journal_gate=True,
                            )
                            actions_out.append({
                                "action": "OPEN_FUTURES",
                                "symbol": sym,
                                "asset_class": "Futures",
                                "side": side,
                                "qty": n_contracts,
                                "price": last_px,
                                "initial_margin": init_mgn,
                                "leverage_ratio": lev,
                                "ok": ok_f,
                                "msg": msg_f,
                            })
                            if ok_f:
                                pf_state = self.engine.mark_to_market(quotes=quotes_override)
            except Exception:
                pass

        return actions_out, pf_state

    def _is_live_portfolio_engine(self) -> bool:
        try:
            return os.path.abspath(self.engine.portfolio_file) == os.path.abspath(PORTFOLIO_FILE)
        except Exception:
            return False

    @staticmethod
    def _mirror_open_to_alpaca_with_meta(
        symbol: str,
        side: str,
        spot_price: float,
        stop_loss_price: float,
        take_profit_price: float,
        cfg: AutoPilotConfig,
        quantity: Optional[int] = None,
        trade_uuid: Optional[str] = None,
        broker: Optional[AlpacaBrokerClient] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Mirror an equity entry onto Alpaca Paper with share-class symbol normalization (`BRK-B` -> `BRK.B`),
        collision-free per-leg `run_id`, and returned broker order metadata for Meridian reconciliation.
        """
        ap = broker or AlpacaBrokerClient(is_paper=True)
        if not ap.is_configured or spot_price <= 0:
            msg = "Alpaca Paper API not configured."
            return False, msg, {"broker_sync_status": "SKIPPED_NOT_CONFIGURED", "broker_sync_error": msg}
        norm_fn = (
            getattr(AlpacaBrokerClient, "_normalize_alpaca_symbol", None)
            or getattr(ap, "_normalize_alpaca_symbol", None)
            or (lambda s: str(s or "").strip().upper().replace("-", "."))
        )
        sym = norm_fn(symbol)
        base_run_id = str(trade_uuid or "").strip()[:34] or uuid.uuid4().hex[:12]
        try:
            held_syms = {norm_fn(p.get("symbol") or "") for p in ap.get_positions()}
            open_syms = {norm_fn(o.get("symbol") or "") for o in ap.get_orders(status="open")}
            if sym in held_syms or sym in open_syms:
                msg = f"Alpaca already holds or has an open order for {sym}."
                return False, msg, {"broker_sync_status": "FAILED", "broker_sync_error": msg}
            acct = ap.get_account()
            acct_eq = float(acct.get("equity_usd") or 0.0)
            acct_cash = float(acct.get("cash_usd") or 0.0)
            acct_bp = float(acct.get("buying_power_usd") or acct_cash)
            eff_funds = acct_bp if float(getattr(cfg, "max_leverage_ratio", 1.0) or 1.0) > 1.0 else acct_cash
            if quantity is not None and int(quantity) > 0:
                ap_qty = int(quantity)
                if acct_eq <= 0 or eff_funds < spot_price:
                    msg = f"Insufficient Alpaca Paper funds (${eff_funds:,.2f}) for {sym}."
                    return False, msg, {"broker_sync_status": "FAILED", "broker_sync_error": msg}
            else:
                if acct_eq <= 0 or eff_funds < spot_price:
                    msg = f"Insufficient Alpaca Paper funds (${eff_funds:,.2f}) for {sym}."
                    return False, msg, {"broker_sync_status": "FAILED", "broker_sync_error": msg}
                budget = min(eff_funds * 0.85, acct_eq * float(cfg.max_deploy_equity_pct))
                ap_qty = max(1, int(budget // spot_price))

            bracket_msg = ""
            if cfg.use_alpaca_bracket_orders and float(stop_loss_price or 0.0) > 0 and float(take_profit_price or 0.0) > 0:
                ok_b, bracket_msg, ord_b = ap.submit_order(
                    symbol=sym,
                    quantity=ap_qty,
                    side=side,
                    order_type="market",
                    time_in_force="day",
                    order_class="bracket",
                    take_profit_price=take_profit_price,
                    stop_loss_price=stop_loss_price,
                    run_id=f"{base_run_id}-b",
                )
                if ok_b:
                    meta = {
                        "alpaca_order_id": str((ord_b or {}).get("id") or (ord_b or {}).get("order_id") or ""),
                        "alpaca_client_order_id": str((ord_b or {}).get("client_order_id") or ""),
                        "broker_sync_status": "SYNCED",
                    }
                    return True, bracket_msg, meta
                logger.warning("Alpaca bracket failed for %s (%s); falling back to market + standalone stop.", sym, bracket_msg)

            ok_m, msg_m, ord_m = ap.submit_order(
                symbol=sym,
                quantity=ap_qty,
                side=side,
                order_type="market",
                time_in_force="day",
                run_id=f"{base_run_id}-m",
            )
            if not ok_m:
                return False, msg_m, {"broker_sync_status": "FAILED", "broker_sync_error": msg_m}

            meta = {
                "alpaca_order_id": str((ord_m or {}).get("id") or (ord_m or {}).get("order_id") or ""),
                "alpaca_client_order_id": str((ord_m or {}).get("client_order_id") or ""),
                "broker_sync_status": "SYNCED",
            }
            if float(stop_loss_price or 0.0) > 0:
                stop_side = "SELL" if str(side or "BUY").upper() == "BUY" else "BUY"
                ok_s, msg_s, _ = ap.submit_order(
                    symbol=sym,
                    quantity=ap_qty,
                    side=stop_side,
                    order_type="stop",
                    stop_price=float(stop_loss_price),
                    time_in_force="gtc",
                    run_id=f"{base_run_id}-s",
                )
                if ok_s:
                    return True, f"{msg_m} | Mandatory standalone stop submitted @ ${float(stop_loss_price):.2f}: {msg_s}", meta
                logger.critical(
                    "Standalone protective stop failed for %s after market fill (%s); triggering emergency unwind.",
                    sym,
                    msg_s,
                )
                try:
                    ap.close_position(sym)
                except Exception as close_exc:
                    logger.warning("Emergency unwind close_position(%s) failed: %s", sym, close_exc)
                err = f"Bracket ({bracket_msg}) and standalone stop ({msg_s}) failed; protective unwind attempted."
                return False, err, {"broker_sync_status": "FAILED", "broker_sync_error": err}

            return True, msg_m, meta
        except Exception as exc:
            err = f"Alpaca mirror error: {exc}"
            return False, err, {"broker_sync_status": "FAILED", "broker_sync_error": err}

    @staticmethod
    def _mirror_open_to_alpaca(
        symbol: str,
        side: str,
        spot_price: float,
        stop_loss_price: float,
        take_profit_price: float,
        cfg: AutoPilotConfig,
        broker: Optional[AlpacaBrokerClient] = None,
    ) -> Tuple[bool, str]:
        """Legacy 2-tuple wrapper around `_mirror_open_to_alpaca_with_meta`."""
        ok, msg, _ = AutoPortfolioManager._mirror_open_to_alpaca_with_meta(
            symbol=symbol,
            side=side,
            spot_price=spot_price,
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
            cfg=cfg,
            broker=broker,
        )
        return ok, msg

    @staticmethod
    def _mirror_option_open_to_alpaca(
        contract_symbol: str,
        side: str,
        mid_price: float,
        cfg: AutoPilotConfig,
    ) -> Tuple[bool, str]:
        """Mirror a single-leg OCC options order onto the user's Alpaca Paper account."""
        ap = AlpacaBrokerClient(is_paper=True)
        cc = (contract_symbol or "").strip().upper()
        if not ap.is_configured or not cc or mid_price <= 0:
            return False, "Alpaca Paper API not configured or invalid option contract."
        try:
            held_syms = {str(p.get("symbol") or "").upper() for p in ap.get_positions()}
            open_syms = {str(o.get("symbol") or "").upper() for o in ap.get_orders(status="open")}
            if cc in held_syms or cc in open_syms:
                return False, f"Alpaca already holds or has an open order for {cc}."
            acct = ap.get_account()
            acct_eq = float(acct.get("equity_usd") or 0.0)
            acct_cash = float(acct.get("cash_usd") or 0.0)
            acct_bp = float(acct.get("buying_power_usd") or acct_cash)
            eff_funds = min(acct_bp, max(acct_cash, acct_bp * 0.5))
            if acct_eq <= 0 or eff_funds < (mid_price * 100.0):
                return False, f"Insufficient Alpaca Paper funds (${eff_funds:,.2f}) for {cc}."
            deriv_pct = float(getattr(cfg, "derivatives_budget_pct", 0.05) or 0.05)
            budget = min(eff_funds * 0.85, acct_eq * deriv_pct)
            ap_qty = int(budget // (mid_price * 100.0))
            ap_qty = max(1, min(ap_qty, 10))
            return ap.submit_order(
                symbol=cc,
                quantity=ap_qty,
                side=side,
                order_type="market",
                asset_class="Options",
                time_in_force="day",
            )[:2]
        except Exception as exc:
            return False, f"Alpaca option mirror error: {exc}"

    @staticmethod
    def _mirror_close_to_alpaca(
        symbol: str,
        broker: Optional[AlpacaBrokerClient] = None,
    ) -> Tuple[bool, str]:
        """Close an equity position on Alpaca Paper if currently open there."""
        ap = broker or AlpacaBrokerClient(is_paper=True)
        if not ap.is_configured:
            return False, "Alpaca Paper API not configured."
        sym = AlpacaBrokerClient._normalize_alpaca_symbol(symbol)
        try:
            held_syms = {AlpacaBrokerClient._normalize_alpaca_symbol(p.get("symbol") or "") for p in ap.get_positions()}
            if sym not in held_syms:
                return False, f"{sym} not open on Alpaca."
            ok, msg, _ = ap.close_position(sym)
            return ok, msg
        except Exception as exc:
            return False, f"Alpaca close mirror error: {exc}"

    def run_cycle(
        self,
        execute_trades: bool = True,
        force_after_hours: Optional[bool] = None,
        min_cooldown_seconds: float = 0.0,
        quotes_override: Optional[Dict[str, float]] = None,
        intraday_ohlcv_override: Optional[Dict[str, pd.DataFrame]] = None,
        daily_ohlcv_override: Optional[Dict[str, pd.DataFrame]] = None,
        now_et_override: Optional[datetime.datetime] = None,
        regime_override: Optional[Dict[str, Any]] = None,
        macro_signals_override: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Run a full mark-to-market -> chart risk evaluation -> exit -> deploy cycle.
        Protected by a thread lock and optional cooldown to avoid duplicate executions.
        """
        with _SLOW_SCAN_LOCK:
            cfg = self.get_config()
            desk_cfg = self.get_desk_v2_config()
            self._sync_engine_leverage(cfg)
            ap_state = load_auto_pilot_state(self.state_path)
            now_epoch = time.time()

            if min_cooldown_seconds > 0 and (now_epoch - float(ap_state.get("last_cycle_ts", 0.0))) < min_cooldown_seconds:
                cached_summary = ap_state.get("last_summary")
                if isinstance(cached_summary, dict):
                    return {**cached_summary, "cooldown_skipped": True}

            now_et = (now_et_override or datetime.datetime.now(ZoneInfo("America/New_York"))).astimezone(
                ZoneInfo("America/New_York")
            )
            market_open = is_us_market_open(now_et)
            eff_after_hours = bool(force_after_hours if force_after_hours is not None else cfg.allow_after_hours_paper)
            allow_exec = execute_trades and (market_open or eff_after_hours)

            t0 = time.perf_counter()
            pf_state = self.engine.mark_to_market(quotes=quotes_override, current_time=now_et)
            chart_analysis = self.analyze_invested_charts(
                portfolio_state=pf_state,
                cfg=cfg,
                ohlcv_map=intraday_ohlcv_override,
            )

            actions: List[Dict[str, Any]] = []
            cycle_exit_timestamps: Dict[str, str] = {}
            if allow_exec:
                for ev in chart_analysis["evaluations"]:
                    if ev["should_close"]:
                        try:
                            exit_px = float(ev.get("current_price") or 0.0) or None
                            ok, msg, _ = self.engine.close_position(
                                ev["position_id"],
                                exit_price=exit_px,
                                reason=ev["close_reason"],
                                **({"current_time": now_et} if now_et_override is not None else {}),
                            )
                            act_close = {
                                "action": "CLOSE",
                                "trigger_type": ev["trigger_type"],
                                "position_id": ev["position_id"],
                                "symbol": ev["symbol"],
                                "ok": ok,
                                "reason": ev["close_reason"],
                                "msg": msg,
                            }
                            if ok:
                                cycle_exit_timestamps[str(ev["symbol"]).upper()] = now_et.isoformat()
                            if ok and ev.get("asset_class") in ("Equities", "Options") and quotes_override is None and cfg.mirror_to_alpaca and self._is_live_portfolio_engine():
                                mirror_sym = ev.get("display_symbol") if ev.get("asset_class") == "Options" else ev["symbol"]
                                ap_ok, ap_msg = self._mirror_close_to_alpaca(mirror_sym)
                                act_close["alpaca_mirror"] = {"ok": ap_ok, "msg": ap_msg}
                            actions.append(act_close)
                        except Exception as exc:
                            actions.append(self._exclude_issue(
                                alert_type="POSITION_CLOSE_EXCLUDED",
                                step_name="slow-scan position close",
                                exc=exc,
                                symbol=str(ev.get("symbol") or "PORTFOLIO"),
                                position_id=str(ev.get("position_id") or ""),
                            ))
                if any(a.get("action") == "CLOSE" and a.get("ok") for a in actions):
                    pf_state = self.engine.mark_to_market(quotes=quotes_override, current_time=now_et)

            cb_state = evaluate_daily_circuit_breakers(
                pf_state,
                ap_state=ap_state,
                desk_v2_cfg=desk_cfg,
                now_et=now_et,
                alert_dispatcher=self.alert_dispatcher,
            )
            eod_blocked, _ = is_eod_entry_cutoff_active(
                now_et=now_et,
                cutoff_hhmm=desk_cfg.eod_entry_cutoff_et,
                allow_after_hours=eff_after_hours,
            )

            open_eq_syms = {
                str(p.get("symbol") or "").upper()
                for p in pf_state.get("positions", [])
                if p.get("asset_class") == "Equities"
            }

            opportunities = self.scan_opportunities(
                open_equity_symbols=open_eq_syms,
                ohlcv_daily_map=daily_ohlcv_override,
                cfg=cfg,
                now_et=now_et,
            )

            # Evaluate deterministic quant agents (<10ms) and trigger non-blocking AI Committee cache refresh
            spot_map = {
                str(p.get("symbol") or "").upper(): float(p.get("current_price") or 0.0)
                for p in pf_state.get("positions", [])
                if p.get("asset_class") != "Options" and float(p.get("current_price") or 0.0) > 0
            }
            quant_committee = self.ai_committee.evaluate_quant_agents(pf_state, spot_prices=spot_map)
            if quotes_override is None:
                ai_committee_verdicts = self.ai_committee.trigger_async_review_if_stale(
                    chart_analysis["evaluations"],
                    opportunities,
                    quant_committee,
                )
            else:
                from tools.ai_portfolio_committee import load_ai_committee_cache
                ai_committee_verdicts = load_ai_committee_cache(self.ai_committee.cache_path)

            cand_ai_map = ai_committee_verdicts.get("candidate_verdicts") or {}
            today_key = now_et.date().isoformat()
            pre_deploy_cb = dict(ap_state.get("daily_circuit_breakers") or {})
            cycle_entry_deltas: Dict[str, int] = {}
            with _DEPLOY_LOCK:
                # Reload latest portfolio + state right before entry commitment so concurrent fast_tick exits/entries are respected.
                pf_state = self.engine.load_portfolio()
                ap_state = migrate_auto_pilot_state(
                    load_auto_pilot_state(self.state_path),
                    open_positions=pf_state.get("positions", []),
                )
                for sym_ex, ts_ex in cycle_exit_timestamps.items():
                    prev_ex = str((ap_state.get("symbol_exit_timestamps") or {}).get(sym_ex) or "")
                    if ts_ex > prev_ex:
                        ap_state.setdefault("symbol_exit_timestamps", {})[sym_ex] = ts_ex
                reloaded_cb = dict(ap_state.get("daily_circuit_breakers") or {})
                if pre_deploy_cb.get("date") == today_key:
                    if reloaded_cb.get("date") != today_key:
                        ap_state["daily_circuit_breakers"] = dict(pre_deploy_cb)
                    else:
                        merged_trigs = list(reloaded_cb.get("triggers") or [])
                        for tr_msg in pre_deploy_cb.get("triggers") or []:
                            if tr_msg not in merged_trigs:
                                merged_trigs.append(tr_msg)
                        reloaded_cb["triggers"] = merged_trigs
                        reloaded_cb["tripped"] = bool(reloaded_cb.get("tripped")) or bool(pre_deploy_cb.get("tripped"))
                        reloaded_cb["alert_dispatched"] = bool(reloaded_cb.get("alert_dispatched")) or bool(
                            pre_deploy_cb.get("alert_dispatched")
                        )
                        ap_state["daily_circuit_breakers"] = reloaded_cb
                cb_state = evaluate_daily_circuit_breakers(
                    pf_state,
                    ap_state=ap_state,
                    desk_v2_cfg=desk_cfg,
                    now_et=now_et,
                    alert_dispatcher=self.alert_dispatcher,
                )
                fresh_open_eq = {
                    str(p.get("symbol") or "").upper()
                    for p in pf_state.get("positions", [])
                    if p.get("asset_class") == "Equities"
                }
                for op in opportunities:
                    op["already_open"] = str(op.get("ticker") or "").upper() in fresh_open_eq
                if quotes_override is None and allow_exec and opportunities:
                    top_syms = [
                        str(op.get("ticker") or "").upper()
                        for op in opportunities[:15]
                        if op.get("ticker") and not op.get("already_open")
                    ]
                    if top_syms:
                        fresh_spots = self.fetch_fast_spots(top_syms)
                        for op in opportunities:
                            t_sym = str(op.get("ticker") or "").upper()
                            if float(fresh_spots.get(t_sym) or 0.0) > 0:
                                op["spot_price"] = float(fresh_spots[t_sym])

                eligible_pairs, reasoning_audits = self._audit_opportunities(
                    opportunities=opportunities,
                    cfg=cfg,
                    ai_committee=ai_committee_verdicts,
                    cand_ai_map=cand_ai_map,
                )
                entries_before = {
                    k: int(v or 0)
                    for k, v in ((ap_state.get("symbol_daily_entries") or {}).get(today_key) or {}).items()
                }
                try:
                    deploy_acts, pf_state = self._execute_mc_auto_deploy_batch(
                        pf_state=pf_state,
                        opportunities=opportunities,
                        cfg=cfg,
                        allow_exec=allow_exec,
                        eff_after_hours=eff_after_hours,
                        cand_ai_map=cand_ai_map,
                        quotes_override=quotes_override,
                        ai_committee=ai_committee_verdicts,
                        precomputed_audits=eligible_pairs,
                        ap_state=ap_state,
                        circuit_breaker_state=cb_state,
                        now_et=now_et,
                        regime_override=regime_override,
                        macro_signals=macro_signals_override,
                    )
                    if deploy_acts:
                        actions.extend(deploy_acts)
                except Exception as exc:
                    actions.append(self._exclude_issue(
                        alert_type="AUTO_DEPLOY_EXCLUDED",
                        step_name="slow-scan MC auto-deploy",
                        exc=exc,
                    ))

                if not cb_state.get("tripped") and not eod_blocked:
                    try:
                        deriv_acts, pf_state = self._deploy_derivatives_setups(
                            pf_state=pf_state,
                            opportunities=opportunities,
                            cfg=cfg,
                            allow_exec=allow_exec,
                            eff_after_hours=eff_after_hours,
                            quotes_override=quotes_override,
                        )
                        if deriv_acts:
                            actions.extend(deriv_acts)
                    except Exception as exc:
                        actions.append(self._exclude_issue(
                            alert_type="DERIVATIVES_DEPLOY_EXCLUDED",
                            step_name="derivatives auto-deploy",
                            exc=exc,
                        ))

                entries_after = {
                    k: int(v or 0)
                    for k, v in ((ap_state.get("symbol_daily_entries") or {}).get(today_key) or {}).items()
                }
                for sym_e, cnt_a in entries_after.items():
                    delta_e = cnt_a - entries_before.get(sym_e, 0)
                    if delta_e > 0:
                        cycle_entry_deltas[sym_e] = delta_e

            watchlist_summary: Dict[str, Any] = {"enabled": bool(getattr(cfg, "enable_dynamic_watchlist", True)), "revised": False}
            if quotes_override is None and getattr(cfg, "enable_dynamic_watchlist", True):
                watchlist_summary = self.revise_dynamic_watchlist(opportunities, portfolio_state=pf_state, cfg=cfg)

            mc_compute_ms = max([float(op.get("mc_compute_ms") or 0.0) for op in opportunities] or [0.0])
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            summary = {
                "timestamp_et": now_et.isoformat(),
                "market_open": market_open,
                "execution_enabled": allow_exec,
                "circuit_breaker_tripped": bool(cb_state.get("tripped")),
                "circuit_breaker_triggers": list(cb_state.get("triggers") or []),
                "eod_cutoff_blocked": bool(eod_blocked),
                "latency_ms": elapsed_ms,
                "mc_compute_ms": mc_compute_ms,
                "total_equity": pf_state["total_equity"],
                "cash_balance": pf_state["cash_balance"],
                "buying_power": pf_state.get("buying_power", pf_state["cash_balance"]),
                "total_invested": pf_state["total_invested"],
                "gross_exposure": pf_state.get("gross_exposure", 0.0),
                "net_exposure": pf_state.get("net_exposure", 0.0),
                "leverage_ratio": pf_state.get("leverage_ratio", 0.0),
                "unrealized_pnl": pf_state["total_unrealized_pnl"],
                "realized_pnl": pf_state["total_realized_pnl"],
                "portfolio_return_pct": pf_state["portfolio_return_pct"],
                "open_positions": len(pf_state.get("positions", [])),
                "actions_taken": actions,
                "watchlist_summary": watchlist_summary,
                "reasoning_audits": reasoning_audits[:10],
                "evaluations": chart_analysis["evaluations"],
                "top_opportunities": opportunities[:10],
            }

            compact_summary = {k: v for k, v in summary.items() if k not in ("evaluations", "top_opportunities")}

            def _merge_cycle_state(latest_state: Dict[str, Any]) -> None:
                exits_map = dict(latest_state.get("symbol_exit_timestamps") or {})
                for sym_ex, ts_ex in cycle_exit_timestamps.items():
                    if ts_ex > str(exits_map.get(sym_ex) or ""):
                        exits_map[sym_ex] = ts_ex
                latest_state["symbol_exit_timestamps"] = exits_map

                day_map = dict(latest_state.get("symbol_daily_entries") or {})
                today_cur = dict(day_map.get(today_key) or {})
                for sym_e, delta_e in cycle_entry_deltas.items():
                    today_cur[sym_e] = int(today_cur.get(sym_e, 0) or 0) + int(delta_e)
                day_map[today_key] = today_cur
                latest_state["symbol_daily_entries"] = day_map

                _merge_cb_records(latest_state, ap_state)
                latest_state["last_cycle_ts"] = now_epoch
                latest_state["last_summary"] = compact_summary

            self._mutate_state_atomic(_merge_cycle_state)
            _append_log_record(compact_summary, log_path=self.log_path)

            return {
                **summary,
                "chart_frames": chart_analysis["chart_frames"],
                "chart_signals": chart_analysis["chart_signals"],
                "opportunities": opportunities,
                "portfolio_state": pf_state,
                "quant_committee": quant_committee,
                "ai_committee": ai_committee_verdicts,
            }

    @staticmethod
    def fetch_fast_spots(symbols: List[str]) -> Dict[str, float]:
        """
        Fetch latest spot prices with Tier 2 WebSocket + Alpaca Data Snapshot priority:
        1. Alpaca IEX WebSocket stream cache (<1ms when streaming live market ticks)
        2. Alpaca Data v2 batched snapshots (~250ms single HTTP call for all US equities)
        3. Concurrent persistent yf.Ticker pool fallback for futures/international/missing symbols
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        clean = sorted({str(s).strip().upper() for s in symbols if str(s).strip()})
        if not clean:
            return {}

        out: Dict[str, float] = {}

        # 1. Millisecond WebSocket stream cache
        try:
            stream = get_alpaca_stream()
            if stream.is_connected:
                out.update(stream.get_fresh_prices(clean, max_age_seconds=5.0))
        except Exception:
            pass

        # 2. Alpaca Data v2 REST snapshots (~250ms batch) for remaining US equity symbols
        missing = [s for s in clean if s not in out]
        us_missing = [s for s in missing if "=" not in s and "." not in s]
        if us_missing:
            try:
                ap = AlpacaBrokerClient(is_paper=True)
                if ap.is_configured:
                    out.update(ap.get_latest_snapshots(us_missing))
            except Exception:
                pass

        remaining = [s for s in clean if s not in out]
        if not remaining:
            return out

        def _get_one(sym: str) -> Tuple[str, Optional[float]]:
            try:
                with _CACHE_LOCK:
                    t_obj = _TICKER_POOL.get(sym)
                    if t_obj is None:
                        t_obj = yf.Ticker(sym)
                        _TICKER_POOL[sym] = t_obj
                fi = getattr(t_obj, "fast_info", None)
                if fi is not None:
                    px = (
                        getattr(fi, "last_price", None)
                        or getattr(fi, "regularMarketPrice", None)
                        or getattr(fi, "previous_close", None)
                    )
                    if px is not None and float(px) > 0:
                        return sym, float(px)
            except Exception:
                pass
            return sym, None

        with ThreadPoolExecutor(max_workers=min(12, len(remaining))) as pool:
            futs = [pool.submit(_get_one, sym) for sym in remaining]
            for fut in as_completed(futs):
                try:
                    sym, px = fut.result()
                    if px is not None and px > 0:
                        out[sym] = px
                except Exception:
                    pass
        return out

    @staticmethod
    def _build_fast_mtm_quotes(
        positions: List[Dict[str, Any]],
        spot_prices: Dict[str, float],
        option_chain_ttl: float = 45.0,
    ) -> Dict[str, float]:
        """
        Build a complete quotes map for PaperTradingEngine.mark_to_market(quotes=...):
        - Equities/ETFs/Futures/Crypto use instant spot_prices.
        - Options use cached option mark if < option_chain_ttl old, or instant Black-Scholes
          repricing from the live underlying spot price (<1ms) so options react immediately
          to underlying spikes without waiting for slow option_chain REST calls.
        """
        quotes: Dict[str, float] = {}
        now_mono = time.monotonic()

        for pos in positions:
            pid = pos.get("position_id", "")
            asset_class = str(pos.get("asset_class") or "Equities")
            sym = str(pos.get("symbol") or "").strip().upper()
            if not sym:
                continue

            if asset_class != "Options":
                lookup_sym = f"{sym}=F" if (asset_class == "Futures" and "=" not in sym) else sym
                if lookup_sym in spot_prices:
                    quotes[sym] = spot_prices[lookup_sym]
                elif sym in spot_prices:
                    quotes[sym] = spot_prices[sym]
                continue

            # Options: prefer fresh cached option mark if very recent, else fast BSM from live underlying spot
            with _CACHE_LOCK:
                cached_opt = _OPTION_MARK_CACHE.get(pid)
            if cached_opt and (now_mono - cached_opt[0]) < option_chain_ttl:
                quotes[pid] = cached_opt[1]
                continue

            opt_meta = pos.get("option_meta") or {}
            underlying = str(opt_meta.get("underlying") or sym).strip().upper()
            expiry = str(opt_meta.get("expiration") or "").strip()
            opt_type = str(opt_meta.get("option_type") or "").strip().lower()
            strike = opt_meta.get("strike")
            spot_u = spot_prices.get(underlying, 0.0)
            if spot_u > 0 and expiry and strike is not None and opt_type in ("call", "put"):
                try:
                    from tools.calc.derivatives_math import BlackScholesEngine
                    exp_dt = datetime.date.fromisoformat(expiry)
                    rem_days = max(1, (exp_dt - datetime.date.today()).days)
                    vol_u = float(opt_meta.get("volatility") or 0.35)
                    rf_u = float(opt_meta.get("risk_free_rate") or 0.045)
                    bsm_res = BlackScholesEngine.price_and_greeks(
                        spot=spot_u,
                        strike=float(strike),
                        time_to_expiry=rem_days / 365.0,
                        risk_free_rate=rf_u,
                        volatility=vol_u,
                        option_type=opt_type,
                    )
                    bsm_px = float(bsm_res.get("price") or 0.0)
                    if bsm_px > 0 and pid:
                        quotes[pid] = float(bsm_px)
                        continue
                except Exception:
                    pass

            # Fallback to current stored option price (never contaminate with underlying spot)
            fallback_opt = float(pos.get("current_price", pos.get("entry_price", 0.0)) or 0.0)
            if pid and fallback_opt > 0:
                quotes[pid] = fallback_opt

        return quotes

    def run_fast_tick(
        self,
        execute_trades: bool = True,
        force_after_hours: Optional[bool] = None,
        quotes_override: Optional[Dict[str, float]] = None,
        now_et_override: Optional[datetime.datetime] = None,
        regime_override: Optional[Dict[str, Any]] = None,
        macro_signals_override: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Ultra-low-latency Fast Risk Tick (<500ms warm):
        1. Fetch only open-position spot quotes concurrently.
        2. Re-price options instantaneously from live underlying spot via Black-Scholes.
        3. Evaluate Stop-Loss, Trailing Profit Lock, Take-Profit, RSI Lock, and Theta Cliff.
        4. Execute immediate protective closes if triggered.
        Does NOT run slow 25-ticker opportunity scans or 5-day OHLCV chart downloads.
        """
        t0 = time.perf_counter()
        cfg = self.get_config()
        desk_cfg = self.get_desk_v2_config()
        self._sync_engine_leverage(cfg)
        now_et = (now_et_override or datetime.datetime.now(ZoneInfo("America/New_York"))).astimezone(
            ZoneInfo("America/New_York")
        )
        market_open = is_us_market_open(now_et)
        eff_after_hours = bool(force_after_hours if force_after_hours is not None else cfg.allow_after_hours_paper)
        allow_exec = execute_trades and (market_open or eff_after_hours)
        today_key = now_et.date().isoformat()

        pre_state = self.engine.load_portfolio()
        positions = list(pre_state.get("positions", []))
        ap_state = migrate_auto_pilot_state(
            load_auto_pilot_state(self.state_path),
            open_positions=positions,
        )

        if quotes_override is not None:
            fast_quotes = dict(quotes_override)
            live_spots = {str(k).upper(): float(v) for k, v in quotes_override.items() if float(v or 0.0) > 0}
        else:
            spot_syms: List[str] = []
            for pos in positions:
                ac = str(pos.get("asset_class") or "Equities")
                sym = str(pos.get("symbol") or "").strip().upper()
                if not sym:
                    continue
                if ac == "Options":
                    u = str((pos.get("option_meta") or {}).get("underlying") or sym).strip().upper()
                    spot_syms.append(u)
                elif ac == "Futures" and "=" not in sym:
                    spot_syms.append(f"{sym}=F")
                else:
                    spot_syms.append(sym)
            if allow_exec and cfg.auto_deploy_cash and cfg.enable_mc_decision_engine and cfg.mc_fast_tick_invest:
                for c_sym in list((ap_state.get("mc_stats_cache") or {}).keys())[:10]:
                    spot_syms.append(str(c_sym).upper())
            live_spots = self.fetch_fast_spots(spot_syms)
            fast_quotes = self._build_fast_mtm_quotes(positions, live_spots)

        pf_state = self.engine.mark_to_market(quotes=fast_quotes, current_time=now_et)
        hwm = dict(ap_state.get("high_water_marks", {}))

        evaluations: List[Dict[str, Any]] = []
        actions: List[Dict[str, Any]] = []
        fast_exit_timestamps: Dict[str, str] = {}
        fast_entry_deltas: Dict[str, int] = {}
        for pos in pf_state.get("positions", []):
            sym = str(pos.get("symbol") or "").strip().upper()
            try:
                with _CACHE_LOCK:
                    cached_sig = dict(_LAST_SIGNAL_CACHE.get(sym, {"ticker": sym, "available": False}))
                ev = evaluate_position_risk_and_chart(pos, cached_sig, cfg, hwm)
                evaluations.append(ev)
            except Exception as exc:
                actions.append(self._exclude_issue(
                    alert_type="POSITION_EVAL_EXCLUDED",
                    step_name="fast-tick position evaluation",
                    exc=exc,
                    symbol=sym or "PORTFOLIO",
                    position_id=str(pos.get("position_id") or ""),
                ))

        if allow_exec:
            for ev in evaluations:
                if ev["should_close"]:
                    try:
                        exit_px = float(ev.get("current_price") or 0.0) or None
                        ok, msg, _ = self.engine.close_position(
                            ev["position_id"],
                            exit_price=exit_px,
                            reason=ev["close_reason"],
                            **({"current_time": now_et} if now_et_override is not None else {}),
                        )
                        act_close = {
                            "action": "CLOSE",
                            "trigger_type": ev["trigger_type"],
                            "position_id": ev["position_id"],
                            "symbol": ev["symbol"],
                            "ok": ok,
                            "reason": ev["close_reason"],
                            "msg": msg,
                        }
                        if ok:
                            sym_ex = str(ev["symbol"]).upper()
                            fast_exit_timestamps[sym_ex] = now_et.isoformat()
                            ap_state.setdefault("symbol_exit_timestamps", {})[sym_ex] = now_et.isoformat()
                        if ok and ev.get("asset_class") in ("Equities", "Options") and quotes_override is None and cfg.mirror_to_alpaca and self._is_live_portfolio_engine():
                            mirror_sym = ev.get("display_symbol") if ev.get("asset_class") == "Options" else ev["symbol"]
                            ap_ok, ap_msg = self._mirror_close_to_alpaca(mirror_sym)
                            act_close["alpaca_mirror"] = {"ok": ap_ok, "msg": ap_msg}
                        actions.append(act_close)
                    except Exception as exc:
                        actions.append(self._exclude_issue(
                            alert_type="POSITION_CLOSE_EXCLUDED",
                            step_name="fast-tick position close",
                            exc=exc,
                            symbol=str(ev.get("symbol") or "PORTFOLIO"),
                            position_id=str(ev.get("position_id") or ""),
                        ))
            if any(a.get("action") == "CLOSE" and a.get("ok") for a in actions):
                pf_state = self.engine.mark_to_market(quotes=fast_quotes, current_time=now_et)

        cb_state = evaluate_daily_circuit_breakers(
            pf_state,
            ap_state=ap_state,
            desk_v2_cfg=desk_cfg,
            now_et=now_et,
            alert_dispatcher=self.alert_dispatcher,
        )

        mc_opps: List[Dict[str, Any]] = []
        mc_compute_ms = 0.0
        if cfg.enable_mc_decision_engine and cfg.mc_fast_tick_invest and live_spots:
            pre_fast_cb = dict(ap_state.get("daily_circuit_breakers") or {})
            try:
                with _DEPLOY_LOCK:
                    pf_state = self.engine.mark_to_market(quotes=fast_quotes, current_time=now_et)
                    latest_ap = migrate_auto_pilot_state(
                        load_auto_pilot_state(self.state_path),
                        open_positions=pf_state.get("positions", []),
                    )
                    ap_state["mc_stats_cache"] = latest_ap.get("mc_stats_cache", ap_state.get("mc_stats_cache", {}))
                    for sym_ex, ts_ex in fast_exit_timestamps.items():
                        ap_state.setdefault("symbol_exit_timestamps", {})[sym_ex] = ts_ex
                    if pre_fast_cb.get("date") == today_key:
                        ap_state["daily_circuit_breakers"] = pre_fast_cb
                    cb_state = evaluate_daily_circuit_breakers(
                        pf_state,
                        ap_state=ap_state,
                        desk_v2_cfg=desk_cfg,
                        now_et=now_et,
                        alert_dispatcher=self.alert_dispatcher,
                    )
                    open_eq_syms = {
                        str(p.get("symbol") or "").upper()
                        for p in pf_state.get("positions", [])
                        if p.get("asset_class") == "Equities"
                    }
                    mc_opps, mc_compute_ms = self._score_cached_candidates_zero_latency(
                        live_spots=live_spots,
                        open_equity_symbols=open_eq_syms,
                        cfg=cfg,
                        ap_state=ap_state,
                    )
                    from tools.ai_portfolio_committee import load_ai_committee_cache
                    ai_cache = load_ai_committee_cache(self.ai_committee.cache_path)
                    entries_before = {
                        k: int(v or 0)
                        for k, v in ((ap_state.get("symbol_daily_entries") or {}).get(today_key) or {}).items()
                    }
                    deploy_act, pf_state = self._execute_mc_auto_deploy(
                        pf_state=pf_state,
                        opportunities=mc_opps,
                        cfg=cfg,
                        allow_exec=allow_exec,
                        eff_after_hours=eff_after_hours,
                        cand_ai_map=ai_cache.get("candidate_verdicts") or {},
                        quotes_override=fast_quotes,
                        ai_committee=ai_cache,
                        ap_state=ap_state,
                        circuit_breaker_state=cb_state,
                        now_et=now_et,
                        regime_override=regime_override,
                        macro_signals=macro_signals_override,
                        allow_alpaca_mirror=(quotes_override is None),
                    )
                    if deploy_act:
                        actions.append(deploy_act)
                    entries_after = {
                        k: int(v or 0)
                        for k, v in ((ap_state.get("symbol_daily_entries") or {}).get(today_key) or {}).items()
                    }
                    for sym_e, cnt_a in entries_after.items():
                        delta_e = cnt_a - entries_before.get(sym_e, 0)
                        if delta_e > 0:
                            fast_entry_deltas[sym_e] = delta_e
            except Exception as exc:
                actions.append(self._exclude_issue(
                    alert_type="FAST_TICK_DEPLOY_EXCLUDED",
                    step_name="fast-tick MC auto-deploy",
                    exc=exc,
                ))

        def _merge_fast_state(latest_state: Dict[str, Any]) -> None:
            merged_hwm = dict(latest_state.get("high_water_marks") or {})
            for k, v in hwm.items():
                merged_hwm[k] = max(float(merged_hwm[k]), float(v)) if k in merged_hwm else float(v)
            latest_state["high_water_marks"] = merged_hwm

            exits_map = dict(latest_state.get("symbol_exit_timestamps") or {})
            for sym_ex, ts_ex in fast_exit_timestamps.items():
                if ts_ex > str(exits_map.get(sym_ex) or ""):
                    exits_map[sym_ex] = ts_ex
            latest_state["symbol_exit_timestamps"] = exits_map

            if fast_entry_deltas:
                day_map = dict(latest_state.get("symbol_daily_entries") or {})
                today_cur = dict(day_map.get(today_key) or {})
                for sym_e, delta_e in fast_entry_deltas.items():
                    today_cur[sym_e] = int(today_cur.get(sym_e, 0) or 0) + int(delta_e)
                day_map[today_key] = today_cur
                latest_state["symbol_daily_entries"] = day_map

            _merge_cb_records(latest_state, ap_state)

        self._mutate_state_atomic(
            _merge_fast_state,
            open_positions=pf_state.get("positions", []),
            save_if_changed_only=True,
        )

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        result = {
            "mode": "FAST_TICK",
            "timestamp_et": now_et.isoformat(),
            "market_open": market_open,
            "execution_enabled": allow_exec,
            "circuit_breaker_tripped": bool(cb_state.get("tripped")),
            "latency_ms": elapsed_ms,
            "mc_compute_ms": mc_compute_ms,
            "mc_top_candidates": mc_opps[:5],
            "total_equity": pf_state["total_equity"],
            "cash_balance": pf_state["cash_balance"],
            "total_invested": pf_state["total_invested"],
            "unrealized_pnl": pf_state["total_unrealized_pnl"],
            "realized_pnl": pf_state["total_realized_pnl"],
            "portfolio_return_pct": pf_state["portfolio_return_pct"],
            "open_positions": len(pf_state.get("positions", [])),
            "actions_taken": actions,
            "evaluations": evaluations,
        }
        if actions:
            _append_log_record(
                {k: v for k, v in result.items() if k != "evaluations"},
                log_path=self.log_path,
            )
        return result

    def run_slow_scan(
        self,
        execute_trades: bool = True,
        force_after_hours: Optional[bool] = None,
        now_et_override: Optional[datetime.datetime] = None,
    ) -> Dict[str, Any]:
        """
        Full 60s refresh: updates option-chain marks cache, refreshes intraday charts/signals,
        runs 25-ticker opportunity scanner, and deploys excess cash into top APPROVED setups.
        """
        res = self.run_cycle(
            execute_trades=execute_trades,
            force_after_hours=force_after_hours,
            min_cooldown_seconds=0.0,
            now_et_override=now_et_override,
        )
        # Seed _OPTION_MARK_CACHE from fresh MTM option marks
        pf_state = res.get("portfolio_state") or self.engine.load_portfolio()
        now_mono = time.monotonic()
        with _CACHE_LOCK:
            for pos in pf_state.get("positions", []):
                if pos.get("asset_class") == "Options" and float(pos.get("current_price") or 0.0) > 0:
                    _OPTION_MARK_CACHE[pos["position_id"]] = (now_mono, float(pos["current_price"]))
        return res
