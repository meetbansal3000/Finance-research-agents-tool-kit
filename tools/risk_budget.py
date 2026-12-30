"""
tools/risk_budget.py - Desk V2 Portfolio Risk Budgeting & Institutional Guardrails.

Provides:
- Volatility-targeted position sizing from NAV risk budget & ATR stop distance
- ATR-based intraday exit bands (1.25x stop, 1.5x trail activation, 0.6x trail, 3.0x TP)
- GICS sector concentration cap enforcement (with safe "OTHER" fallback)
- Rolling SPY/QQQ dollar-beta collar (+/- max_net_beta_exposure) with regime override
- Sub-$10 and illiquid short-entry filter
- Macro index regime gate (SPY / QQQ / IWM)
- Intraday drawdown kill-switch, trade anomaly cap, symbol round-trip cap, cooldown & EOD cutoff
- Structured audit logging of blocked/scaled trades to `journal/blocked_trades.jsonl`
"""

from __future__ import annotations

import datetime
import logging
import math
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import numpy as np

from tools.desk_config import DeskV2Config, load_desk_v2_config

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BLOCKED_TRADES_LOG_PATH = PROJECT_ROOT / "journal" / "blocked_trades.jsonl"
DEFAULT_BETA_CACHE_PATH = PROJECT_ROOT / "journal" / "beta_cache.json"

ET_TZ = ZoneInfo("America/New_York")
IST_TZ = ZoneInfo("Asia/Kolkata")
_LOG_WRITE_LOCK = threading.Lock()
_BETA_CACHE_LOCK = threading.Lock()
_OCC_OPTION_RE = re.compile(r"^([A-Z]{1,6})\d{6}[CP]\d{8}$")

# Static rolling beta cache fallback (populated/updated dynamically when series exist)
_ROLLING_BETA_CACHE: Dict[str, float] = {
    "SPY": 1.0,
    "IVV": 1.0,
    "VOO": 1.0,
    "QQQ": 1.18,
    "IWM": 1.15,
    "DIA": 0.90,
    "TQQQ": 3.0,
    "SQQQ": -3.0,
    "SOXL": 3.0,
    "SOXS": -3.0,
    "UPRO": 3.0,
    "NVDL": 2.0,
    "TLT": -0.25,
    "GLD": 0.15,
    "SLV": 0.35,
    "NVDA": 1.75,
    "AMD": 1.65,
    "AVGO": 1.45,
    "MU": 1.50,
    "TSLA": 1.85,
    "COIN": 2.10,
    "MSTR": 2.25,
    "SMCI": 1.90,
    "ARM": 1.60,
    "PLTR": 1.65,
    "META": 1.30,
    "AMZN": 1.20,
    "MSFT": 1.05,
    "AAPL": 1.10,
    "GOOGL": 1.15,
    "UNH": 0.70,
    "LLY": 0.65,
    "XOM": 0.75,
    "CVX": 0.75,
    "WMT": 0.60,
    "COST": 0.75,
    "JPM": 1.05,
    # Indian NSE Benchmarks & Liquid Nifty 50 Betas (vs NIFTY 50)
    "^NSEI": 1.0,
    "NIFTYBEES.NS": 1.0,
    "BANKBEES.NS": 1.15,
    "GOLDBEES.NS": 0.10,
    "ITBEES.NS": 1.05,
    "RELIANCE.NS": 1.05,
    "TCS.NS": 0.85,
    "INFY.NS": 0.95,
    "HDFCBANK.NS": 1.05,
    "ICICIBANK.NS": 1.10,
    "SBIN.NS": 1.25,
    "AXISBANK.NS": 1.20,
    "KOTAKBANK.NS": 0.95,
    "BAJFINANCE.NS": 1.30,
    "BHARTIARTL.NS": 0.85,
    "LT.NS": 1.15,
    "ITC.NS": 0.70,
    "HINDUNILVR.NS": 0.65,
    "MARUTI.NS": 0.95,
    "M&M.NS": 1.10,
    "SUNPHARMA.NS": 0.65,
    "TITAN.NS": 0.95,
    "NTPC.NS": 0.95,
    "POWERGRID.NS": 0.80,
    "TATASTEEL.NS": 1.35,
    "WIPRO.NS": 0.95,
    "HCLTECH.NS": 0.90,
    "ADANIENT.NS": 1.65,
    "ADANIPORTS.NS": 1.40,
    "HAL.NS": 1.25,
    "BEL.NS": 1.30,
    "TRENT.NS": 1.25,
    "ULTRACEMCO.NS": 0.95,
    "ASIANPAINT.NS": 0.75,
}

# GICS Sector classification table for core equities & sector ETFs (fallback: "OTHER")
GICS_SECTOR_MAP: Dict[str, str] = {
    # Information Technology & Tech-heavy ETFs
    "AAPL": "Information Technology",
    "MSFT": "Information Technology",
    "NVDA": "Information Technology",
    "AMD": "Information Technology",
    "AVGO": "Information Technology",
    "MU": "Information Technology",
    "TSM": "Information Technology",
    "ARM": "Information Technology",
    "MRVL": "Information Technology",
    "QCOM": "Information Technology",
    "AMAT": "Information Technology",
    "LRCX": "Information Technology",
    "KLAC": "Information Technology",
    "ANET": "Information Technology",
    "CRM": "Information Technology",
    "ADBE": "Information Technology",
    "PANW": "Information Technology",
    "CRWD": "Information Technology",
    "NOW": "Information Technology",
    "SNOW": "Information Technology",
    "PLTR": "Information Technology",
    "ORCL": "Information Technology",
    "APP": "Information Technology",
    "SMCI": "Information Technology",
    "INTC": "Information Technology",
    "CSCO": "Information Technology",
    "TXN": "Information Technology",
    "ENPH": "Information Technology",
    "XLK": "Information Technology",
    "SMH": "Information Technology",
    "QQQ": "Information Technology",
    "TQQQ": "Information Technology",
    "SQQQ": "Information Technology",
    "SOXL": "Information Technology",
    "SOXS": "Information Technology",
    "NVDL": "Information Technology",
    # Communication Services
    "META": "Communication Services",
    "GOOGL": "Communication Services",
    "GOOG": "Communication Services",
    "NFLX": "Communication Services",
    "DIS": "Communication Services",
    "SNAP": "Communication Services",
    "T": "Communication Services",
    "VZ": "Communication Services",
    "TMUS": "Communication Services",
    "AMC": "Communication Services",
    "XLC": "Communication Services",
    # Consumer Discretionary
    "AMZN": "Consumer Discretionary",
    "TSLA": "Consumer Discretionary",
    "HD": "Consumer Discretionary",
    "MCD": "Consumer Discretionary",
    "NKE": "Consumer Discretionary",
    "SBUX": "Consumer Discretionary",
    "ABNB": "Consumer Discretionary",
    "CHWY": "Consumer Discretionary",
    "RIVN": "Consumer Discretionary",
    "LCID": "Consumer Discretionary",
    "CVNA": "Consumer Discretionary",
    "PTON": "Consumer Discretionary",
    "GME": "Consumer Discretionary",
    "XLY": "Consumer Discretionary",
    # Consumer Staples
    "COST": "Consumer Staples",
    "WMT": "Consumer Staples",
    "PG": "Consumer Staples",
    "KO": "Consumer Staples",
    "PEP": "Consumer Staples",
    "PM": "Consumer Staples",
    "BYND": "Consumer Staples",
    "XLP": "Consumer Staples",
    # Financials
    "JPM": "Financials",
    "GS": "Financials",
    "MS": "Financials",
    "BAC": "Financials",
    "WFC": "Financials",
    "C": "Financials",
    "V": "Financials",
    "MA": "Financials",
    "BLK": "Financials",
    "BRK.B": "Financials",
    "BRK-B": "Financials",
    "HOOD": "Financials",
    "SOFI": "Financials",
    "COIN": "Financials",
    "UPST": "Financials",
    "MSTR": "Financials",
    "VIRT": "Financials",
    "XLF": "Financials",
    # Health Care
    "UNH": "Health Care",
    "LLY": "Health Care",
    "NVO": "Health Care",
    "JNJ": "Health Care",
    "PFE": "Health Care",
    "ABBV": "Health Care",
    "MRK": "Health Care",
    "TMO": "Health Care",
    "ISRG": "Health Care",
    "REGN": "Health Care",
    "VRTX": "Health Care",
    "MRNA": "Health Care",
    "XBI": "Health Care",
    "XLV": "Health Care",
    # Industrials
    "CAT": "Industrials",
    "GE": "Industrials",
    "LMT": "Industrials",
    "RTX": "Industrials",
    "BA": "Industrials",
    "UPS": "Industrials",
    "HON": "Industrials",
    "DE": "Industrials",
    "UBER": "Industrials",
    "SHOP": "Industrials",
    "PLUG": "Industrials",
    "XLI": "Industrials",
    # Energy
    "XOM": "Energy",
    "CVX": "Energy",
    "COP": "Energy",
    "SLB": "Energy",
    "OXY": "Energy",
    "XLE": "Energy",
    "USO": "Energy",
    # Materials / Commodities / Utilities / Real Estate / Broad Index
    "GLD": "Materials",
    "SLV": "Materials",
    "NEM": "Materials",
    "FCX": "Materials",
    "LIN": "Materials",
    "XLB": "Materials",
    "NEE": "Utilities",
    "XLU": "Utilities",
    "AMT": "Real Estate",
    "XLRE": "Real Estate",
    "SPY": "Broad Index",
    "IWM": "Broad Index",
    "DIA": "Broad Index",
    "UPRO": "Broad Index",
    "IVV": "Broad Index",
    "VOO": "Broad Index",
    "TLT": "Fixed Income",
    # Indian NSE Equities & ETFs
    "RELIANCE.NS": "Energy",
    "ONGC.NS": "Energy",
    "BPCL.NS": "Energy",
    "COALINDIA.NS": "Energy",
    "TCS.NS": "Information Technology",
    "INFY.NS": "Information Technology",
    "WIPRO.NS": "Information Technology",
    "HCLTECH.NS": "Information Technology",
    "TECHM.NS": "Information Technology",
    "ITBEES.NS": "Information Technology",
    "HDFCBANK.NS": "Financials",
    "ICICIBANK.NS": "Financials",
    "SBIN.NS": "Financials",
    "AXISBANK.NS": "Financials",
    "KOTAKBANK.NS": "Financials",
    "BAJFINANCE.NS": "Financials",
    "BAJAJFINSV.NS": "Financials",
    "BANKBEES.NS": "Financials",
    "BHARTIARTL.NS": "Communication Services",
    "LT.NS": "Industrials",
    "HAL.NS": "Industrials",
    "BEL.NS": "Industrials",
    "ADANIPORTS.NS": "Industrials",
    "ADANIENT.NS": "Industrials",
    "ITC.NS": "Consumer Staples",
    "HINDUNILVR.NS": "Consumer Staples",
    "NESTLEIND.NS": "Consumer Staples",
    "MARUTI.NS": "Consumer Discretionary",
    "M&M.NS": "Consumer Discretionary",
    "TITAN.NS": "Consumer Discretionary",
    "TRENT.NS": "Consumer Discretionary",
    "ASIANPAINT.NS": "Materials",
    "TATASTEEL.NS": "Materials",
    "JSWSTEEL.NS": "Materials",
    "ULTRACEMCO.NS": "Materials",
    "GOLDBEES.NS": "Materials",
    "SUNPHARMA.NS": "Health Care",
    "CIPLA.NS": "Health Care",
    "DRREDDY.NS": "Health Care",
    "NTPC.NS": "Utilities",
    "POWERGRID.NS": "Utilities",
    "NIFTYBEES.NS": "Broad Index",
    "^NSEI": "Broad Index",
}


def normalize_root_symbol(symbol: str) -> str:
    """Extract canonical uppercase equity root symbol (handles OCC option tickers)."""
    sym = str(symbol or "").strip().upper()
    m = _OCC_OPTION_RE.match(sym)
    if m:
        return m.group(1)
    if sym == "BRK-B":
        return "BRK.B"
    return sym


def get_gics_sector(symbol: str, custom_sector_map: Optional[Dict[str, str]] = None) -> str:
    """Map a ticker symbol to its GICS sector with safe fallback `'OTHER'`."""
    raw = str(symbol or "").strip().upper()
    root = normalize_root_symbol(raw)
    if custom_sector_map:
        if raw in custom_sector_map:
            return str(custom_sector_map[raw] or "OTHER")
        if root in custom_sector_map:
            return str(custom_sector_map[root] or "OTHER")
    if raw in GICS_SECTOR_MAP:
        return GICS_SECTOR_MAP[raw]
    return GICS_SECTOR_MAP.get(root, "OTHER")


def _position_notional(pos: Dict[str, Any]) -> float:
    qty = abs(float(pos.get("quantity") or 0.0))
    px = float(pos.get("current_price") or pos.get("entry_price") or 0.0)
    mult = float(pos.get("multiplier") or 1.0)
    if qty <= 0.0 or px <= 0.0:
        return abs(float(pos.get("market_value") or 0.0))
    return qty * px * mult


def compute_atr_exit_bands(
    entry_price: float,
    atr14: float,
    side: str = "BUY",
    *,
    stop_atr_mult: float = 1.25,
    trail_act_atr_mult: float = 1.5,
    trail_dist_atr_mult: float = 0.6,
    tp_atr_mult: float = 3.0,
    min_sl_pct: float = 1.0,
    max_sl_pct: float = 6.0,
    min_act_pct: float = 1.2,
    max_act_pct: float = 7.5,
    min_trail_pct: float = 0.5,
    max_trail_pct: float = 3.0,
    min_tp_pct: float = 2.4,
    max_tp_pct: float = 15.0,
    min_rr: float = 1.5,
) -> Dict[str, float]:
    """
    Compute ATR-derived intraday exit bands (1.25x SL, 1.5x trail activation,
    0.6x trail drawdown, 3.0x TP) clamped by sane min/max percentage floors and caps.
    """
    px = max(0.01, float(entry_price or 0.0))
    atr_val = max(0.0, float(atr14 or 0.0))
    atr_pct = (atr_val / px) * 100.0 if atr_val > 0.0 else 2.0

    sl_pct = float(np.clip(stop_atr_mult * atr_pct, min_sl_pct, max_sl_pct))
    act_pct = float(np.clip(trail_act_atr_mult * atr_pct, min_act_pct, max_act_pct))
    trail_pct = float(np.clip(trail_dist_atr_mult * atr_pct, min_trail_pct, max_trail_pct))
    raw_tp_pct = float(np.clip(tp_atr_mult * atr_pct, min_tp_pct, max_tp_pct))
    tp_pct = max(raw_tp_pct, round(sl_pct * max(min_rr, 1.5), 2))
    tp_pct = min(max_tp_pct, tp_pct)

    is_short = str(side or "BUY").upper() == "SELL"
    if is_short:
        stop_px = round(px * (1.0 + sl_pct / 100.0), 2)
        tp_px = round(max(0.01, px * (1.0 - tp_pct / 100.0)), 2)
    else:
        stop_px = round(max(0.01, px * (1.0 - sl_pct / 100.0)), 2)
        tp_px = round(px * (1.0 + tp_pct / 100.0), 2)

    return {
        "atr_pct": round(atr_pct, 3),
        "stop_loss_pct": round(sl_pct, 2),
        "trailing_activation_pct": round(act_pct, 2),
        "trailing_drawdown_pct": round(trail_pct, 2),
        "take_profit_pct": round(tp_pct, 2),
        "stop_loss_price": stop_px,
        "take_profit_price": tp_px,
        "reward_risk_ratio": round(tp_pct / max(0.01, sl_pct), 2),
    }


def compute_vol_targeted_position_size(
    *,
    equity_usd: float,
    entry_price: float,
    stop_price: Optional[float] = None,
    atr14: float = 0.0,
    side: str = "BUY",
    available_buying_power: Optional[float] = None,
    config: Optional[DeskV2Config] = None,
    risk_scale_factor: float = 1.0,
) -> Dict[str, Any]:
    """
    Compute share count using fixed NAV risk per trade and ATR-derived / explicit stop distance:
        shares = floor((equity * risk_per_trade_nav_pct) / max(abs(entry_price - stop_price), min_stop_distance))
    Capped by `max_single_position_pct` and `available_buying_power`.
    """
    cfg = config or load_desk_v2_config()
    eq = max(0.0, float(equity_usd or 0.0))
    px = float(entry_price or 0.0)
    if eq <= 0.0 or px <= 0.0:
        return {
            "shares": 0,
            "notional_usd": 0.0,
            "risk_budget_usd": 0.0,
            "stop_distance_usd": 0.0,
            "stop_price": 0.0,
            "capped_by": "INVALID_INPUT",
        }

    min_stop_dist = max(0.01, px * float(cfg.min_stop_distance_pct))
    atr_val = max(0.0, float(atr14 or 0.0))
    is_short = str(side or "BUY").upper() == "SELL"

    if stop_price is not None and float(stop_price) > 0.0:
        eff_stop_px = float(stop_price)
        raw_stop_dist = abs(px - eff_stop_px)
    elif atr_val > 0.0:
        raw_stop_dist = atr_val * float(cfg.atr_stop_multiplier)
        eff_stop_px = round(px + raw_stop_dist, 2) if is_short else round(max(0.01, px - raw_stop_dist), 2)
    else:
        raw_stop_dist = max(min_stop_dist, px * 0.02)
        eff_stop_px = round(px + raw_stop_dist, 2) if is_short else round(max(0.01, px - raw_stop_dist), 2)

    stop_dist = max(raw_stop_dist, min_stop_dist)
    eff_risk_pct = float(cfg.risk_per_trade_nav_pct) * max(0.05, min(1.0, float(risk_scale_factor)))
    risk_budget_usd = eq * eff_risk_pct

    vol_target_shares = int(math.floor(risk_budget_usd / stop_dist))
    single_cap_usd = eq * float(cfg.max_single_position_pct)
    max_single_shares = int(math.floor(single_cap_usd / px))

    bp_shares = vol_target_shares
    if available_buying_power is not None:
        bp_shares = max(0, int(math.floor(max(0.0, float(available_buying_power)) / px)))

    final_shares = max(0, min(vol_target_shares, max_single_shares, bp_shares))
    capped_by = "VOL_TARGET"
    if final_shares == 0:
        capped_by = "ZERO_SHARES"
    elif available_buying_power is not None and bp_shares < min(vol_target_shares, max_single_shares):
        capped_by = "BUYING_POWER"
    elif max_single_shares < vol_target_shares:
        capped_by = "MAX_SINGLE_POSITION_PCT"

    return {
        "shares": final_shares,
        "vol_target_shares": vol_target_shares,
        "max_single_shares": max_single_shares,
        "notional_usd": round(final_shares * px, 2),
        "risk_budget_usd": round(risk_budget_usd, 2),
        "actual_risk_usd": round(final_shares * stop_dist, 2),
        "stop_distance_usd": round(stop_dist, 4),
        "stop_price": eff_stop_px,
        "capped_by": capped_by,
    }


def check_sector_concentration(
    *,
    symbol: str,
    proposed_notional_usd: float,
    positions: Sequence[Dict[str, Any]],
    equity_usd: float,
    max_sector_gross_pct: float = 0.25,
    allow_scale_down: bool = False,
    min_scaled_notional_usd: float = 100.0,
    custom_sector_map: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Verify whether adding `proposed_notional_usd` breaches GICS sector gross limit."""
    sector = get_gics_sector(symbol, custom_sector_map=custom_sector_map)
    eq = max(1.0, float(equity_usd or 1.0))
    current_sector_gross = 0.0
    for pos in positions:
        pos_sym = str(pos.get("symbol") or "").strip().upper()
        if get_gics_sector(pos_sym, custom_sector_map=custom_sector_map) == sector:
            current_sector_gross += _position_notional(pos)

    cap_usd = eq * float(max_sector_gross_pct)
    projected_usd = current_sector_gross + max(0.0, float(proposed_notional_usd))
    projected_pct = projected_usd / eq
    remaining_usd = max(0.0, cap_usd - current_sector_gross)

    if projected_usd <= cap_usd + 1e-6:
        return {
            "allowed": True,
            "scaled": False,
            "sector": sector,
            "current_sector_gross_pct": round(current_sector_gross / eq, 4),
            "projected_sector_gross_pct": round(projected_pct, 4),
            "max_sector_gross_pct": float(max_sector_gross_pct),
            "approved_notional_usd": round(float(proposed_notional_usd), 2),
            "rule": "SECTOR_CONCENTRATION_CAP",
            "reason": "OK",
        }

    if allow_scale_down and remaining_usd >= float(min_scaled_notional_usd):
        return {
            "allowed": True,
            "scaled": True,
            "sector": sector,
            "current_sector_gross_pct": round(current_sector_gross / eq, 4),
            "projected_sector_gross_pct": round((current_sector_gross + remaining_usd) / eq, 4),
            "max_sector_gross_pct": float(max_sector_gross_pct),
            "approved_notional_usd": round(remaining_usd, 2),
            "rule": "SECTOR_CONCENTRATION_CAP",
            "reason": (
                f"Scaled down {symbol} ({sector}) from ${proposed_notional_usd:,.0f} to "
                f"${remaining_usd:,.0f} to stay within {max_sector_gross_pct * 100:.1f}% sector gross limit."
            ),
        }

    return {
        "allowed": False,
        "scaled": False,
        "sector": sector,
        "current_sector_gross_pct": round(current_sector_gross / eq, 4),
        "projected_sector_gross_pct": round(projected_pct, 4),
        "max_sector_gross_pct": float(max_sector_gross_pct),
        "approved_notional_usd": 0.0,
        "rule": "SECTOR_CONCENTRATION_CAP",
        "reason": (
            f"{sector} gross exposure {projected_pct * 100:.1f}% exceeds "
            f"{max_sector_gross_pct * 100:.1f}% cap (current {current_sector_gross / eq * 100:.1f}%)."
        ),
    }


def estimate_rolling_beta(
    symbol: str,
    asset_returns: Optional[Sequence[float]] = None,
    benchmark_returns: Optional[Sequence[float]] = None,
    *,
    beta_overrides: Optional[Dict[str, float]] = None,
) -> float:
    """
    Estimate rolling beta against SPY/QQQ benchmark returns, updating the module cache
    when sufficient history is supplied, and safely falling back to cache or `1.0`.
    """
    sym = normalize_root_symbol(symbol)
    if beta_overrides and sym in beta_overrides and beta_overrides[sym] is not None:
        return float(beta_overrides[sym])

    if asset_returns is not None and benchmark_returns is not None:
        n = min(len(asset_returns), len(benchmark_returns))
        if n >= 15:
            a = np.asarray(asset_returns[-n:], dtype=float)
            b = np.asarray(benchmark_returns[-n:], dtype=float)
            mask = np.isfinite(a) & np.isfinite(b)
            if int(np.sum(mask)) >= 15:
                b_var = float(np.var(b[mask]))
                if b_var > 1e-12:
                    cov = float(np.cov(a[mask], b[mask], ddof=0)[0, 1])
                    beta_val = float(np.clip(cov / b_var, -3.0, 4.0))
                    with _BETA_CACHE_LOCK:
                        _ROLLING_BETA_CACHE[sym] = round(beta_val, 3)
                    return round(beta_val, 3)

    with _BETA_CACHE_LOCK:
        if sym in _ROLLING_BETA_CACHE:
            return float(_ROLLING_BETA_CACHE[sym])
    return 1.0


def compute_portfolio_dollar_beta(
    positions: Sequence[Dict[str, Any]],
    equity_usd: float,
    *,
    beta_overrides: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Compute approximate portfolio net & gross dollar-beta exposure against SPY/QQQ."""
    eq = max(1.0, float(equity_usd or 1.0))
    net_beta_dollars = 0.0
    gross_beta_dollars = 0.0
    by_symbol: Dict[str, float] = {}

    for pos in positions:
        sym = str(pos.get("symbol") or "").strip().upper()
        notional = _position_notional(pos)
        if notional <= 0.0:
            continue
        side = str(pos.get("side") or "BUY").upper()
        signed = notional if side == "BUY" else -notional
        if pos.get("asset_class") == "Options" and pos.get("delta") is not None:
            signed *= float(pos.get("delta"))
        beta = estimate_rolling_beta(sym, beta_overrides=beta_overrides)
        beta_dollars = signed * beta
        net_beta_dollars += beta_dollars
        gross_beta_dollars += abs(beta_dollars)
        by_symbol[sym] = round(beta_dollars / eq, 4)

    return {
        "net_beta_dollars": round(net_beta_dollars, 2),
        "gross_beta_dollars": round(gross_beta_dollars, 2),
        "net_beta_exposure": round(net_beta_dollars / eq, 4),
        "gross_beta_exposure": round(gross_beta_dollars / eq, 4),
        "by_symbol": by_symbol,
    }


def check_beta_collar(
    *,
    symbol: str,
    side: str,
    proposed_notional_usd: float,
    positions: Sequence[Dict[str, Any]],
    equity_usd: float,
    max_net_beta_exposure: float = 0.35,
    beta_overrides: Optional[Dict[str, float]] = None,
    regime_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Block new same-direction entries when portfolio net dollar-beta breaches
    `±max_net_beta_exposure` unless a validated `regime_override` is active.
    """
    eq = max(1.0, float(equity_usd or 1.0))
    port_beta = compute_portfolio_dollar_beta(positions, eq, beta_overrides=beta_overrides)
    curr_net = float(port_beta["net_beta_exposure"])

    cand_beta = estimate_rolling_beta(symbol, beta_overrides=beta_overrides)
    clean_side = str(side or "BUY").upper()
    signed_cand_notional = float(proposed_notional_usd) if clean_side == "BUY" else -float(proposed_notional_usd)
    delta_beta = (signed_cand_notional * cand_beta) / eq
    projected_net = curr_net + delta_beta

    override_valid = bool(
        isinstance(regime_override, dict)
        and regime_override.get("approved") is True
        and str(regime_override.get("reason") or "").strip()
    )

    cap = abs(float(max_net_beta_exposure))
    same_direction_long_breach = delta_beta > 0.0 and projected_net > cap
    same_direction_short_breach = delta_beta < 0.0 and projected_net < -cap

    # Allow risk-reducing hedges that move portfolio net beta strictly closer to zero
    reduces_existing_skew = abs(projected_net) < abs(curr_net) - 1e-6

    if (same_direction_long_breach or same_direction_short_breach) and not reduces_existing_skew and not override_valid:
        return {
            "allowed": False,
            "rule": "BETA_COLLAR_BREACH",
            "candidate_beta": round(cand_beta, 3),
            "current_net_beta": round(curr_net, 4),
            "projected_net_beta": round(projected_net, 4),
            "max_net_beta_exposure": cap,
            "regime_override_applied": False,
            "reason": (
                f"Projected net dollar-beta {projected_net:+.3f} breaches ±{cap:.2f} collar "
                f"(current {curr_net:+.3f}, delta {delta_beta:+.3f} for {clean_side} {symbol})."
            ),
        }

    return {
        "allowed": True,
        "rule": "BETA_COLLAR_BREACH",
        "candidate_beta": round(cand_beta, 3),
        "current_net_beta": round(curr_net, 4),
        "projected_net_beta": round(projected_net, 4),
        "max_net_beta_exposure": cap,
        "regime_override_applied": override_valid and (same_direction_long_breach or same_direction_short_breach),
        "reason": "OK",
    }


def check_short_eligibility(
    *,
    symbol: str,
    side: str,
    entry_price: float,
    avg_volume: float,
    min_short_price_usd: float = 10.0,
    min_short_avg_volume: float = 500_000.0,
) -> Dict[str, Any]:
    """Block autonomous shorts on sub-$10 or illiquid (< 500k ADV) names."""
    if str(side or "BUY").upper() != "SELL":
        return {"allowed": True, "rule": "SHORT_ELIGIBILITY", "reason": "OK"}

    px = float(entry_price or 0.0)
    vol = float(avg_volume or 0.0)
    if px < float(min_short_price_usd):
        return {
            "allowed": False,
            "rule": "MIN_SHORT_PRICE_FILTER",
            "metric": px,
            "limit": float(min_short_price_usd),
            "reason": f"Short blocked on {symbol}: price ${px:.2f} < ${min_short_price_usd:.2f} floor.",
        }
    if vol < float(min_short_avg_volume):
        return {
            "allowed": False,
            "rule": "MIN_SHORT_LIQUIDITY_FILTER",
            "metric": vol,
            "limit": float(min_short_avg_volume),
            "reason": f"Short blocked on {symbol}: avg volume {vol:,.0f} < {min_short_avg_volume:,.0f} minimum.",
        }
    return {"allowed": True, "rule": "SHORT_ELIGIBILITY", "reason": "OK"}


def check_macro_regime_gate(
    *,
    side: str,
    macro_signals: Optional[Dict[str, Dict[str, Any]]] = None,
    action: str = "scale",
    scale_factor: float = 0.5,
) -> Dict[str, Any]:
    """
    Evaluate SPY/QQQ/IWM trend alignment against proposed trade direction.
    Counter-trend trades are either blocked or risk-scaled cleanly depending on `action`.
    """
    if not macro_signals:
        return {
            "allowed": True,
            "risk_scale": 1.0,
            "regime": "UNAVAILABLE",
            "rule": "MACRO_REGIME_GATE",
            "reason": "OK",
        }

    benchmarks = ("NIFTYBEES.NS", "BANKBEES.NS", "^NSEI") if any(k in macro_signals for k in ("NIFTYBEES.NS", "BANKBEES.NS", "^NSEI")) else ("SPY", "QQQ", "IWM")
    bear_count = 0
    bull_count = 0
    checked = 0
    for idx in benchmarks:
        sig = macro_signals.get(idx)
        if not isinstance(sig, dict) or not sig.get("available", True):
            continue
        checked += 1
        trend = str(sig.get("trend") or "").upper()
        mom = float(sig.get("momentum_score", 50) or 50)
        intraday_chg = float(sig.get("intraday_change_pct", 0.0) or 0.0)
        if intraday_chg >= 0.75 or (trend in ("UPTREND", "BULLISH_BREAKOUT") and mom >= 62 and intraday_chg > -0.50):
            bull_count += 1
        elif intraday_chg <= -0.75 or (trend == "DOWNTREND" and mom <= 38 and intraday_chg < 0.50):
            bear_count += 1

    if checked == 0:
        return {
            "allowed": True,
            "risk_scale": 1.0,
            "regime": "UNAVAILABLE",
            "rule": "MACRO_REGIME_GATE",
            "reason": "OK",
        }

    majority = 2 if checked >= 2 else 1
    clean_side = str(side or "BUY").upper()
    counter_trend_long = clean_side == "BUY" and bear_count >= majority
    counter_trend_short = clean_side == "SELL" and bull_count >= majority

    if counter_trend_long or counter_trend_short:
        regime_tag = "STRONG_DOWNTREND" if counter_trend_long else "STRONG_UPTREND"
        if str(action).lower() == "block":
            return {
                "allowed": False,
                "risk_scale": 0.0,
                "regime": regime_tag,
                "rule": "MACRO_REGIME_COUNTERTREND",
                "reason": f"Counter-trend {clean_side} blocked against macro index regime ({regime_tag}).",
            }
        return {
            "allowed": True,
            "risk_scale": float(np.clip(scale_factor, 0.1, 1.0)),
            "regime": regime_tag,
            "rule": "MACRO_REGIME_COUNTERTREND",
            "reason": f"Counter-trend {clean_side} risk-scaled ({scale_factor:.2f}x) against {regime_tag}.",
        }

    return {
        "allowed": True,
        "risk_scale": 1.0,
        "regime": "ALIGNED_OR_NEUTRAL",
        "rule": "MACRO_REGIME_GATE",
        "reason": "OK",
    }


def is_eod_entry_cutoff_active(
    now_et: Optional[datetime.datetime] = None,
    cutoff_hhmm: str = "15:25",
    *,
    allow_after_hours: bool = False,
    market_region: str = "US",
) -> Tuple[bool, str]:
    """
    Return `(blocked, reason)` when session time is on or after `cutoff_hhmm`
    or on exchange holidays.
    Exits and stop-losses remain active; only new entries are halted.
    """
    if allow_after_hours:
        return False, "AFTER_HOURS_OVERRIDE"
    reg = (market_region or "US").strip().upper()
    if reg == "IN":
        from tools.market_calendar import is_nse_holiday
        dt_ist = (now_et or datetime.datetime.now(IST_TZ)).astimezone(IST_TZ)
        d_ist = dt_ist.date()
        if is_nse_holiday(d_ist):
            return True, f"NSE holiday ({d_ist.isoformat()}): new entries halted."
        eff_label = "15:10" if str(cutoff_hhmm or "") in ("", "15:25") else str(cutoff_hhmm)
        parts = eff_label.split(":", 1)
        cutoff_t = datetime.time(int(parts[0]), int(parts[1]))
        if dt_ist.weekday() < 5 and dt_ist.time() >= cutoff_t:
            return True, f"NSE EOD entry cutoff active ({dt_ist.strftime('%H:%M')} IST >= {eff_label} IST)."
        return False, "WITHIN_ENTRY_WINDOW"

    from tools.market_calendar import is_nyse_early_close, is_nyse_holiday, nyse_session_close_time

    dt_et = (now_et or datetime.datetime.now(ET_TZ)).astimezone(ET_TZ)
    d_et = dt_et.date()
    if is_nyse_holiday(d_et):
        return True, f"NYSE holiday ({d_et.isoformat()}): new entries halted."
    parts = str(cutoff_hhmm or "15:25").split(":", 1)
    cutoff_t = datetime.time(int(parts[0]), int(parts[1]))
    eff_label = str(cutoff_hhmm or "15:25")
    if is_nyse_early_close(d_et):
        early_close_dt = datetime.datetime.combine(d_et, nyse_session_close_time(d_et), tzinfo=ET_TZ)
        early_cutoff_t = (early_close_dt - datetime.timedelta(minutes=35)).time()
        if early_cutoff_t < cutoff_t:
            cutoff_t = early_cutoff_t
            eff_label = early_cutoff_t.strftime("%H:%M")
    if dt_et.weekday() < 5 and dt_et.time() >= cutoff_t:
        return True, f"EOD entry cutoff active ({dt_et.strftime('%H:%M')} ET >= {eff_label} ET)."
    return False, "WITHIN_ENTRY_WINDOW"


def _parse_iso_dt_et(raw: Any) -> Optional[datetime.datetime]:
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        dt = datetime.datetime.fromisoformat(txt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(ET_TZ)
    except Exception:
        return None


def evaluate_daily_circuit_breakers(
    pf_state: Dict[str, Any],
    *,
    ap_state: Optional[Dict[str, Any]] = None,
    desk_v2_cfg: Optional[DeskV2Config] = None,
    now_et: Optional[datetime.datetime] = None,
    alert_dispatcher: Any = None,
) -> Dict[str, Any]:
    """
    Evaluate session circuit breakers halting NEW entries (while exits remain active):
      1. Realized daily drawdown >= `intraday_drawdown_halt_pct` (2.0%)
      2. Daily closed trade count > `daily_closed_trade_anomaly_cap` (40)
      3. Any single symbol exceeds `max_entries_per_symbol_per_day` (3) round-trips today
    Dispatches a CRITICAL Telegram/webhook alert on first trip of the day.
    """
    cfg = desk_v2_cfg or load_desk_v2_config()
    dt_et = (now_et or datetime.datetime.now(ET_TZ)).astimezone(ET_TZ)
    today_str = dt_et.date().isoformat()

    cb_store = dict((ap_state or {}).get("daily_circuit_breakers") or {})
    if cb_store.get("date") != today_str:
        start_eq = float(pf_state.get("total_equity") or pf_state.get("initial_cash") or 100_000.0)
        cb_store = {
            "date": today_str,
            "start_equity": start_eq,
            "tripped": False,
            "triggers": [],
            "alert_dispatched": False,
        }
    else:
        start_eq = float(cb_store.get("start_equity") or pf_state.get("initial_cash") or pf_state.get("total_equity") or 100_000.0)

    closed_trades = list(pf_state.get("closed_trades") or [])
    closed_today: List[Dict[str, Any]] = []
    round_trips_by_symbol: Dict[str, int] = {}
    last_exit_by_symbol: Dict[str, datetime.datetime] = {}
    stopped_out_symbols_today: set = set()

    for tr in closed_trades:
        ts_raw = tr.get("closed_at") or tr.get("exit_timestamp") or tr.get("timestamp")
        tr_dt = _parse_iso_dt_et(ts_raw)
        is_today = (tr_dt.date().isoformat() == today_str) if tr_dt is not None else False
        if not is_today:
            continue
        closed_today.append(tr)
        sym = str(tr.get("symbol") or "").strip().upper()
        if sym:
            round_trips_by_symbol[sym] = round_trips_by_symbol.get(sym, 0) + 1
            if tr_dt is not None and (sym not in last_exit_by_symbol or tr_dt > last_exit_by_symbol[sym]):
                last_exit_by_symbol[sym] = tr_dt
            reason_u = str(tr.get("close_reason") or tr.get("reason") or "").upper()
            if "STOP_LOSS" in reason_u or "BREAKDOWN" in reason_u:
                stopped_out_symbols_today.add(sym)

    # Merge explicit runtime exit timestamps recorded in auto_pilot_state
    for sym, ts_iso in ((ap_state or {}).get("symbol_exit_timestamps") or {}).items():
        parsed = _parse_iso_dt_et(ts_iso)
        sym_u = str(sym or "").strip().upper()
        if sym_u and parsed is not None:
            if sym_u not in last_exit_by_symbol or parsed > last_exit_by_symbol[sym_u]:
                last_exit_by_symbol[sym_u] = parsed

    realized_today = sum(
        float(t.get("net_realized_pnl", t.get("realized_pnl", 0.0)) or 0.0)
        for t in closed_today
    )
    realized_dd_pct = max(0.0, -realized_today / max(1.0, start_eq))

    triggers: List[str] = list(cb_store.get("triggers") or [])
    if realized_dd_pct >= float(cfg.intraday_drawdown_halt_pct):
        msg = f"REALIZED_DRAWDOWN_LIMIT: -{realized_dd_pct * 100:.2f}% <= -{cfg.intraday_drawdown_halt_pct * 100:.1f}%"
        if msg not in triggers:
            triggers.append(msg)

    if len(closed_today) > int(cfg.daily_closed_trade_anomaly_cap):
        msg = f"CLOSED_TRADE_ANOMALY_CAP: {len(closed_today)} > {cfg.daily_closed_trade_anomaly_cap}"
        if msg not in triggers:
            triggers.append(msg)

    max_rt_sym = ""
    max_rt_cnt = 0
    for sym, cnt in round_trips_by_symbol.items():
        if cnt > max_rt_cnt:
            max_rt_cnt = cnt
            max_rt_sym = sym
    if max_rt_cnt > int(cfg.max_entries_per_symbol_per_day):
        msg = f"SYMBOL_ROUND_TRIP_CAP: {max_rt_sym} {max_rt_cnt} > {cfg.max_entries_per_symbol_per_day}"
        if msg not in triggers:
            triggers.append(msg)

    tripped = bool(cb_store.get("tripped")) or bool(triggers)
    if tripped and not cb_store.get("alert_dispatched"):
        summary_msg = f"Intraday circuit breaker tripped ({today_str}): " + "; ".join(triggers or ["HALTED"])
        try:
            dispatcher = alert_dispatcher
            if dispatcher is None:
                from tools.alert_dispatcher import WebhookAlertDispatcher
                dispatcher = WebhookAlertDispatcher()
            dispatcher.dispatch_risk_alert(
                alert_type="INTRADAY_CIRCUIT_BREAKER",
                severity="CRITICAL",
                message=summary_msg,
                symbol="PORTFOLIO",
                metrics={
                    "realized_today_usd": round(realized_today, 2),
                    "realized_drawdown_pct": round(realized_dd_pct * 100.0, 2),
                    "closed_trades_today": len(closed_today),
                    "max_symbol_round_trips": max_rt_cnt,
                    "triggers": triggers,
                },
                force=True,
            )
            cb_store["alert_dispatched"] = True
        except Exception as exc:
            logger.warning("Failed to dispatch CRITICAL circuit-breaker alert: %s", exc)

    cb_store["tripped"] = tripped
    cb_store["triggers"] = triggers
    if ap_state is not None:
        ap_state["daily_circuit_breakers"] = cb_store

    return {
        "date": today_str,
        "tripped": tripped,
        "triggers": triggers,
        "realized_today_usd": round(realized_today, 2),
        "realized_drawdown_pct": round(realized_dd_pct, 4),
        "closed_trades_today": len(closed_today),
        "round_trips_by_symbol": round_trips_by_symbol,
        "last_exit_by_symbol": last_exit_by_symbol,
        "stopped_out_symbols_today": sorted(stopped_out_symbols_today),
        "alert_dispatched": bool(cb_store.get("alert_dispatched")),
    }


def record_blocked_trade(
    record: Dict[str, Any],
    *,
    log_path: Optional[os.PathLike[str] | str] = None,
) -> Path:
    """Append a structured risk rejection or scale-down record to `blocked_trades.jsonl`."""
    target = Path(log_path) if log_path is not None else DEFAULT_BLOCKED_TRADES_LOG_PATH
    raw_t = str(target)
    if "\x00" in raw_t:
        raise ValueError("Invalid null byte in blocked_trades log_path")
    target_path = os.path.normpath(os.path.abspath(raw_t))
    base_dir = os.path.normpath(os.path.abspath(os.path.dirname(target_path)))
    if not target_path.startswith(base_dir + os.sep):
        raise ValueError(f"Unsafe blocked_trades path: {target_path!r}")
    payload = {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        **record,
    }
    from tools.file_io import append_jsonl_rotating

    return append_jsonl_rotating(target_path, payload)


class RiskBudgetEngine:
    """
    Unified Desk V2 pre-trade risk gate and volatility-targeted sizing engine.
    All controls respect `DeskV2Config` flags and audit blocked/scaled trades.
    """

    def __init__(
        self,
        config: Optional[DeskV2Config] = None,
        *,
        blocked_trades_log_path: Optional[os.PathLike[str] | str] = None,
        custom_sector_map: Optional[Dict[str, str]] = None,
    ):
        self.config = config or load_desk_v2_config()
        self.blocked_trades_log_path = (
            Path(blocked_trades_log_path)
            if blocked_trades_log_path is not None
            else DEFAULT_BLOCKED_TRADES_LOG_PATH
        )
        self.custom_sector_map = custom_sector_map

    def _audit_block(
        self,
        *,
        symbol: str,
        side: str,
        signal_source: str,
        rule: str,
        rejection_reason: str,
        action: str = "BLOCKED",
        metric: Optional[Any] = None,
        limit: Optional[Any] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        record_blocked_trade(
            {
                "symbol": str(symbol).upper(),
                "side": str(side).upper(),
                "signal_source": str(signal_source),
                "rule": rule,
                "rejection_reason": rejection_reason,
                "action": action,
                "metric": metric,
                "limit": limit,
                "details": details or {},
            },
            log_path=self.blocked_trades_log_path,
        )

    def evaluate_entry(
        self,
        *,
        symbol: str,
        side: str,
        entry_price: float,
        stop_price: Optional[float] = None,
        atr14: float = 0.0,
        avg_volume: float = 1_000_000.0,
        positions: Sequence[Dict[str, Any]] = (),
        equity_usd: float = 100_000.0,
        available_buying_power: Optional[float] = None,
        signal_source: str = "Meridian Auto-Pilot",
        beta_overrides: Optional[Dict[str, float]] = None,
        macro_signals: Optional[Dict[str, Dict[str, Any]]] = None,
        regime_override: Optional[Dict[str, Any]] = None,
        circuit_breaker_state: Optional[Dict[str, Any]] = None,
        daily_symbol_entries: Optional[Dict[str, int]] = None,
        now_et: Optional[datetime.datetime] = None,
        allow_after_hours: bool = False,
        allow_sector_scale_down: bool = True,
        min_order_usd: float = 0.0,
        market_region: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run full Desk V2 risk checks and sizing for a proposed equity/ETF entry."""
        from tools.market_calendar import is_indian_market_symbol
        cfg = self.config
        sym = str(symbol or "").strip().upper()
        clean_side = str(side or "BUY").upper()
        eff_region = (market_region or ("IN" if is_indian_market_symbol(sym) else "US")).strip().upper()
        eff_tz = IST_TZ if eff_region == "IN" else ET_TZ
        dt_et = (now_et or datetime.datetime.now(eff_tz)).astimezone(eff_tz)

        def _reject(rule: str, reason: str, metric: Any = None, limit: Any = None, **extra: Any) -> Dict[str, Any]:
            self._audit_block(
                symbol=sym,
                side=clean_side,
                signal_source=signal_source,
                rule=rule,
                rejection_reason=reason,
                action="BLOCKED",
                metric=metric,
                limit=limit,
                details=extra,
            )
            return {
                "allowed": False,
                "shares": 0,
                "notional_usd": 0.0,
                "rule": rule,
                "rejection_reason": reason,
                **extra,
            }

        # 1. Hard EOD entry cutoff (15:25 ET US / 15:10 IST India)
        cutoff_hit, cutoff_reason = is_eod_entry_cutoff_active(
            now_et=dt_et,
            cutoff_hhmm=cfg.eod_entry_cutoff_et,
            allow_after_hours=allow_after_hours,
            market_region=eff_region,
        )
        if cutoff_hit:
            return _reject("EOD_ENTRY_CUTOFF", cutoff_reason, metric=dt_et.strftime("%H:%M"), limit=cfg.eod_entry_cutoff_et)

        # 2. Circuit breaker halt + symbol daily entry cap + 20m post-exit cooldown
        if circuit_breaker_state:
            if circuit_breaker_state.get("tripped"):
                return _reject(
                    "INTRADAY_CIRCUIT_BREAKER",
                    "; ".join(circuit_breaker_state.get("triggers") or ["Intraday circuit breaker active."]),
                )
            rt_cnt = int((circuit_breaker_state.get("round_trips_by_symbol") or {}).get(sym, 0))
            open_or_day_entries = int((daily_symbol_entries or {}).get(sym, rt_cnt))
            eff_entries = max(rt_cnt, open_or_day_entries)
            if eff_entries >= int(cfg.max_entries_per_symbol_per_day):
                return _reject(
                    "SYMBOL_DAILY_ENTRY_CAP",
                    f"{sym} reached daily entry cap ({eff_entries} >= {cfg.max_entries_per_symbol_per_day}).",
                    metric=eff_entries,
                    limit=cfg.max_entries_per_symbol_per_day,
                )
            if sym in set(circuit_breaker_state.get("stopped_out_symbols_today") or ()):
                return _reject(
                    "STOP_LOSS_SAME_DAY_LOCK",
                    f"{sym} already stopped out today; same-day re-entry locked.",
                    metric=sym,
                    limit="1_STOP_LOSS_PER_DAY",
                )
            last_exit = (circuit_breaker_state.get("last_exit_by_symbol") or {}).get(sym)
            if isinstance(last_exit, datetime.datetime) and int(cfg.post_exit_cooldown_minutes) > 0:
                mins_since = (dt_et - last_exit).total_seconds() / 60.0
                if 0.0 <= mins_since < float(cfg.post_exit_cooldown_minutes):
                    return _reject(
                        "POST_EXIT_COOLDOWN",
                        f"{sym} exited {mins_since:.1f}m ago (< {cfg.post_exit_cooldown_minutes}m cooldown).",
                        metric=round(mins_since, 2),
                        limit=cfg.post_exit_cooldown_minutes,
                    )

        # 3. Sub-$10 & illiquid short filter
        short_chk = check_short_eligibility(
            symbol=sym,
            side=clean_side,
            entry_price=entry_price,
            avg_volume=avg_volume,
            min_short_price_usd=cfg.min_short_price_usd,
            min_short_avg_volume=cfg.min_short_avg_volume,
        )
        if not short_chk["allowed"]:
            return _reject(
                short_chk["rule"],
                short_chk["reason"],
                metric=short_chk.get("metric"),
                limit=short_chk.get("limit"),
            )

        # 4. Macro index regime gate (SPY/QQQ/IWM)
        risk_scale = 1.0
        macro_chk = {"allowed": True, "risk_scale": 1.0, "regime": "DISABLED", "reason": "OK"}
        if getattr(cfg, "enable_macro_regime_gate", True) and macro_signals:
            macro_chk = check_macro_regime_gate(
                side=clean_side,
                macro_signals=macro_signals,
                action=getattr(cfg, "macro_regime_action", "scale"),
                scale_factor=getattr(cfg, "macro_regime_scale_factor", 0.5),
            )
            if not macro_chk["allowed"]:
                return _reject("MACRO_REGIME_COUNTERTREND", macro_chk["reason"], regime=macro_chk["regime"])
            risk_scale = float(macro_chk.get("risk_scale", 1.0))

        # 5. Volatility-targeted position sizing (gated by enable_vol_targeted_sizing)
        if cfg.enable_vol_targeted_sizing:
            sizing = compute_vol_targeted_position_size(
                equity_usd=equity_usd,
                entry_price=entry_price,
                stop_price=stop_price,
                atr14=atr14,
                side=clean_side,
                available_buying_power=available_buying_power,
                config=cfg,
                risk_scale_factor=risk_scale,
            )
        else:
            cap_usd = float(equity_usd) * float(cfg.max_single_position_pct) * risk_scale
            if available_buying_power is not None:
                cap_usd = min(cap_usd, max(0.0, float(available_buying_power)))
            sh = int(math.floor(cap_usd / max(0.01, float(entry_price))))
            sizing = {
                "shares": sh,
                "notional_usd": round(sh * float(entry_price), 2),
                "stop_price": stop_price or 0.0,
                "stop_distance_usd": abs(float(entry_price) - float(stop_price or entry_price)),
                "risk_budget_usd": round(float(equity_usd) * float(cfg.risk_per_trade_nav_pct), 2),
                "capped_by": "STATIC_POSITION_CAP",
            }

        shares = int(sizing["shares"])
        if shares < 1:
            return _reject("INSUFFICIENT_SIZE_OR_BUYING_POWER", "Computed position size < 1 share.", sizing=sizing)

        notional_usd = float(shares * entry_price)

        # 5b. 1-minute volume participation cap to prevent excessive TCA market-impact slippage
        if cfg.enable_vol_targeted_sizing and float(avg_volume or 0.0) > 0.0:
            est_1m_shares = max(100.0, float(avg_volume) / 390.0)
            max_part_mult = max(0.08, float(cfg.max_vol_participation_pct) * 4.0)
            max_1m_shares = max(1, int(math.floor(est_1m_shares * max_part_mult)))
            if shares > max_1m_shares:
                scaled_notional = float(max_1m_shares * entry_price)
                if min_order_usd > 0 and scaled_notional < float(min_order_usd):
                    return _reject(
                        "LIQUIDITY_PARTICIPATION_CAP",
                        f"{sym} max 1m-liquidity order (${scaled_notional:,.0f}, {max_1m_shares} sh) below min_order_usd (${min_order_usd:,.0f}).",
                        metric=round(shares / est_1m_shares * 100.0, 2),
                        limit=round(max_part_mult * 100.0, 2),
                    )
                shares = max_1m_shares
                notional_usd = scaled_notional
                self._audit_block(
                    symbol=sym,
                    side=clean_side,
                    signal_source=signal_source,
                    rule="LIQUIDITY_PARTICIPATION_CAP",
                    rejection_reason=f"Scaled {sym} to {shares} sh (${notional_usd:,.0f}) to bound 1m volume participation.",
                    action="SCALED_DOWN",
                    metric=round(shares / est_1m_shares * 100.0, 2),
                    limit=round(max_part_mult * 100.0, 2),
                )

        # 6. Sector concentration & SPY/QQQ beta collar (gated by enable_sector_beta_caps)
        sector_chk: Dict[str, Any] = {"allowed": True, "scaled": False, "sector": get_gics_sector(sym, self.custom_sector_map)}
        beta_chk: Dict[str, Any] = {"allowed": True}
        if cfg.enable_sector_beta_caps:
            sector_chk = check_sector_concentration(
                symbol=sym,
                proposed_notional_usd=notional_usd,
                positions=positions,
                equity_usd=equity_usd,
                max_sector_gross_pct=cfg.max_sector_gross_pct,
                allow_scale_down=allow_sector_scale_down,
                min_scaled_notional_usd=max(float(entry_price), float(min_order_usd)),
                custom_sector_map=self.custom_sector_map,
            )
            if not sector_chk["allowed"]:
                return _reject(
                    sector_chk["rule"],
                    sector_chk["reason"],
                    metric=sector_chk.get("projected_sector_gross_pct"),
                    limit=sector_chk.get("max_sector_gross_pct"),
                    sector=sector_chk.get("sector"),
                )
            if sector_chk.get("scaled"):
                scaled_shares = int(math.floor(float(sector_chk["approved_notional_usd"]) / float(entry_price)))
                if scaled_shares < 1:
                    return _reject(
                        "SECTOR_CONCENTRATION_CAP",
                        f"Remaining sector capacity in {sector_chk['sector']} < 1 share.",
                        metric=sector_chk.get("projected_sector_gross_pct"),
                        limit=sector_chk.get("max_sector_gross_pct"),
                    )
                shares = scaled_shares
                notional_usd = float(shares * entry_price)
                self._audit_block(
                    symbol=sym,
                    side=clean_side,
                    signal_source=signal_source,
                    rule="SECTOR_CONCENTRATION_CAP",
                    rejection_reason=sector_chk["reason"],
                    action="SCALED_DOWN",
                    metric=sector_chk.get("projected_sector_gross_pct"),
                    limit=sector_chk.get("max_sector_gross_pct"),
                    details={"approved_shares": shares, "approved_notional_usd": round(notional_usd, 2)},
                )

            beta_chk = check_beta_collar(
                symbol=sym,
                side=clean_side,
                proposed_notional_usd=notional_usd,
                positions=positions,
                equity_usd=equity_usd,
                max_net_beta_exposure=cfg.max_net_beta_exposure,
                beta_overrides=beta_overrides,
                regime_override=regime_override,
            )
            if not beta_chk["allowed"]:
                return _reject(
                    beta_chk["rule"],
                    beta_chk["reason"],
                    metric=beta_chk.get("projected_net_beta"),
                    limit=beta_chk.get("max_net_beta_exposure"),
                    current_net_beta=beta_chk.get("current_net_beta"),
                )

        return {
            "allowed": True,
            "shares": shares,
            "notional_usd": round(notional_usd, 2),
            "sizing": sizing,
            "sector_check": sector_chk,
            "beta_check": beta_chk,
            "macro_check": macro_chk,
            "rejection_reason": None,
        }


def iter_gics_sectors() -> Iterable[str]:
    """Return unique GICS sector labels configured in the static mapper."""
    return sorted(set(GICS_SECTOR_MAP.values()) | {"OTHER"})
