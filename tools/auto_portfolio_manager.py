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
import math
import os
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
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
from tools.file_io import FileLock, append_jsonl_rotating, atomic_write_json
from tools.gs_quant_bridge import GsQuantBridge
from tools.paper_trading import PORTFOLIO_FILE, PaperTradingEngine, get_paper_trading_engine
from tools.risk_budget import (
    DEFAULT_BLOCKED_TRADES_LOG_PATH,
    RiskBudgetEngine,
    compute_atr_exit_bands,
    evaluate_daily_circuit_breakers,
    is_eod_entry_cutoff_active,
    record_blocked_trade,
)
from tools.risk_engine import (
    PortfolioRiskConfig,
    PortfolioRiskEngine,
    load_t1_macro_snapshot,
)
from tools.sleeve_tracker import DEFAULT_SHADOW_TRADES_LOG_PATH, ShadowSleeveEngine
from tools.tca_model import TCAModelV2


def _estimate_tca_roundtrip_pct(
    *,
    spot_price: float,
    avg_volume: float,
    sigma_daily: float,
    side: str = "BUY",
    notional_usd: float = 50_000.0,
    market_region: Optional[str] = None,
    symbol: Optional[str] = None,
) -> float:
    """Estimate round-trip TCA v2 friction as a decimal fraction (e.g. 0.0024 = 24 bps)."""
    px = max(0.01, float(spot_price or 0.0))
    adv = max(100.0, float(avg_volume or 1_000_000.0))
    est_1m_shares = max(100.0, adv / 390.0)
    capped_notional = min(max(px, float(notional_usd or 50_000.0)), est_1m_shares * 0.08 * px)
    qty = max(1.0, capped_notional / px)
    vol_pct = max(0.2, float(sigma_daily or 0.018) * 100.0)
    entry_tca = TCAModelV2.calculate_execution_costs(
        asset_class="Equities",
        side=side,
        quantity=qty,
        price=px,
        daily_volatility_pct=vol_pct,
        average_daily_volume=adv,
        market_region=market_region,
        symbol=symbol,
    )
    bps = float(entry_tca.get("friction_basis_points") or 6.0)
    return round(max(0.0004, min(0.05, (bps * 2.0) / 10_000.0)), 6)


def check_orb_liquidity_floor(
    *,
    symbol: str,
    entry_price: float,
    avg_volume: Optional[float],
    volume_data_available: bool = True,
    min_adv_usd: float = 25_000_000.0,
) -> Dict[str, Any]:
    """Verify minimum average daily dollar volume (`ADV_usd >= min_adv_usd`) for ORB entries when data exists."""
    sym = str(symbol or "").strip().upper()
    floor_usd = max(0.0, float(min_adv_usd or 0.0))
    if not volume_data_available or avg_volume is None or float(entry_price or 0.0) <= 0.0:
        return {
            "allowed": True,
            "rule": "OK",
            "symbol": sym,
            "adv_shares": None,
            "adv_usd": None,
            "min_adv_usd": floor_usd,
            "metric": None,
            "limit": floor_usd,
            "rejection_reason": None,
        }
    adv_shares = max(0.0, float(avg_volume))
    adv_usd = max(0.0, float(entry_price)) * adv_shares
    if adv_usd < floor_usd:
        return {
            "allowed": False,
            "rule": "ORB_LIQUIDITY_FLOOR",
            "symbol": sym,
            "adv_shares": round(adv_shares, 2),
            "adv_usd": round(adv_usd, 2),
            "min_adv_usd": floor_usd,
            "metric": round(adv_usd, 2),
            "limit": floor_usd,
            "rejection_reason": (
                f"ORB_LIQUIDITY_FLOOR: {sym} ADV ${adv_usd:,.0f} < ${floor_usd:,.0f} minimum."
            ),
        }
    return {
        "allowed": True,
        "rule": "OK",
        "symbol": sym,
        "adv_shares": round(adv_shares, 2),
        "adv_usd": round(adv_usd, 2),
        "min_adv_usd": floor_usd,
        "metric": round(adv_usd, 2),
        "limit": floor_usd,
        "rejection_reason": None,
    }


def evaluate_orb_tca_liquidity_gate(
    *,
    symbol: str,
    side: str,
    quantity: float,
    entry_price: float,
    stop_loss_price: float,
    take_profit_price: float,
    avg_volume: Optional[float] = None,
    volume_data_available: bool = True,
    daily_volatility_pct: float = 1.80,
    recent_1m_volume: Optional[float] = None,
    live_bid: Optional[float] = None,
    live_ask: Optional[float] = None,
    intraday_change_pct: Optional[float] = None,
    is_htb: bool = False,
    desk_config: Optional[DeskV2Config] = None,
    max_roundtrip_tca_bps: Optional[float] = None,
    max_friction_reward_pct: Optional[float] = None,
    min_adv_usd: Optional[float] = None,
    min_net_rr: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Pre-trade TCA v2 friction, liquidity, and net R:R gate for `day-trader-skill ORB` entries.

    Blocks candidates when:
    1. ADV_usd < min_adv_usd (`ORB_LIQUIDITY_FLOOR`, when volume/price data is available)
    2. Estimated round-trip TCAModelV2 friction > max_roundtrip_tca_bps (`ORB_TCA_FRICTION_CAP`)
    3. Estimated round-trip friction > max_friction_reward_pct of expected reward (`ORB_TCA_FRICTION_CAP`)
    4. Net reward-to-risk ratio after round-trip friction < min_net_rr (`ORB_TCA_FRICTION_CAP`)
    """
    cfg_v2 = desk_config or load_desk_v2_config()
    sym = str(symbol or "").strip().upper()
    clean_side = "SELL" if str(side or "BUY").strip().upper() in ("SELL", "SHORT") else "BUY"
    px = float(entry_price or 0.0)
    sl_px = float(stop_loss_price or 0.0)
    tp_px = float(take_profit_price or 0.0)
    qty = float(quantity or 0.0)

    eff_max_rt_bps = float(
        max_roundtrip_tca_bps
        if max_roundtrip_tca_bps is not None
        else getattr(cfg_v2, "orb_max_roundtrip_tca_bps", 25.0)
    )
    eff_max_reward_share = float(
        max_friction_reward_pct
        if max_friction_reward_pct is not None
        else getattr(cfg_v2, "orb_max_friction_reward_pct", 0.25)
    )
    eff_min_adv_usd = float(
        min_adv_usd
        if min_adv_usd is not None
        else getattr(cfg_v2, "orb_min_adv_usd", 25_000_000.0)
    )
    eff_min_net_rr = float(
        min_net_rr
        if min_net_rr is not None
        else getattr(cfg_v2, "orb_min_net_rr", 1.8)
    )

    liq_chk = check_orb_liquidity_floor(
        symbol=sym,
        entry_price=px,
        avg_volume=avg_volume,
        volume_data_available=volume_data_available,
        min_adv_usd=eff_min_adv_usd,
    )

    if qty <= 0.0 or px <= 0.0:
        return {
            "allowed": False,
            "rule": "ORB_TCA_FRICTION_CAP",
            "rejection_reason": f"ORB_TCA_FRICTION_CAP: {sym} invalid order quantity ({qty}) or entry price ({px}).",
            "metric": None,
            "limit": None,
            "symbol": sym,
            "side": clean_side,
            "quantity": qty,
            "entry_price": px,
            "adv_usd": liq_chk.get("adv_usd"),
            "min_adv_usd": eff_min_adv_usd,
        }

    eff_adv = float(avg_volume) if (avg_volume is not None and float(avg_volume) > 0.0) else 500_000.0
    eff_vol_pct = max(0.2, float(daily_volatility_pct or 1.80))
    exit_side = "SELL" if clean_side == "BUY" else "BUY"

    entry_tca = TCAModelV2.calculate_execution_costs(
        asset_class="Equities",
        side=clean_side,
        quantity=qty,
        price=px,
        daily_volatility_pct=eff_vol_pct,
        average_daily_volume=eff_adv,
        recent_1m_volume=recent_1m_volume,
        live_bid=live_bid,
        live_ask=live_ask,
        intraday_change_pct=intraday_change_pct if clean_side == "SELL" else None,
        is_htb=is_htb,
        config=cfg_v2,
    )
    exit_tca = TCAModelV2.calculate_execution_costs(
        asset_class="Equities",
        side=exit_side,
        quantity=qty,
        price=px,
        daily_volatility_pct=eff_vol_pct,
        average_daily_volume=eff_adv,
        recent_1m_volume=recent_1m_volume,
        live_bid=live_bid,
        live_ask=live_ask,
        intraday_change_pct=None,
        is_htb=is_htb,
        config=cfg_v2,
    )

    notional_usd = qty * px
    entry_friction_usd = float(entry_tca.get("total_friction_usd") or 0.0)
    exit_friction_usd = float(exit_tca.get("total_friction_usd") or 0.0)
    rt_usd = entry_friction_usd + exit_friction_usd
    rt_bps = (rt_usd / max(1e-6, notional_usd)) * 10_000.0

    if clean_side == "BUY":
        reward_per_share = max(0.0, tp_px - px)
        risk_per_share = max(0.0, px - sl_px)
    else:
        reward_per_share = max(0.0, px - tp_px)
        risk_per_share = max(0.0, sl_px - px)

    gross_reward_usd = reward_per_share * qty
    gross_risk_usd = risk_per_share * qty
    gross_rr = (gross_reward_usd / gross_risk_usd) if gross_risk_usd > 0.0 else 0.0
    friction_reward_ratio = (rt_usd / gross_reward_usd) if gross_reward_usd > 0.0 else float("inf")
    net_reward_usd = gross_reward_usd - rt_usd
    net_risk_usd = gross_risk_usd + rt_usd
    net_rr = (net_reward_usd / net_risk_usd) if (gross_risk_usd > 0.0 and net_risk_usd > 0.0) else 0.0

    result: Dict[str, Any] = {
        "allowed": True,
        "rule": "OK",
        "rejection_reason": None,
        "metric": round(rt_bps, 2),
        "limit": eff_max_rt_bps,
        "symbol": sym,
        "side": clean_side,
        "quantity": qty,
        "entry_price": round(px, 4),
        "stop_loss_price": round(sl_px, 4),
        "take_profit_price": round(tp_px, 4),
        "notional_usd": round(notional_usd, 2),
        "adv_shares": liq_chk.get("adv_shares"),
        "adv_usd": liq_chk.get("adv_usd"),
        "min_adv_usd": eff_min_adv_usd,
        "liquidity_tier": entry_tca.get("liquidity_tier"),
        "entry_friction_usd": round(entry_friction_usd, 2),
        "exit_friction_usd": round(exit_friction_usd, 2),
        "roundtrip_friction_usd": round(rt_usd, 2),
        "roundtrip_friction_bps": round(rt_bps, 2),
        "max_roundtrip_tca_bps": eff_max_rt_bps,
        "gross_reward_usd": round(gross_reward_usd, 2),
        "gross_risk_usd": round(gross_risk_usd, 2),
        "gross_rr": round(gross_rr, 3),
        "friction_to_reward_pct": round(friction_reward_ratio * 100.0, 2) if math.isfinite(friction_reward_ratio) else None,
        "max_friction_reward_pct": round(eff_max_reward_share * 100.0, 2),
        "net_reward_usd": round(net_reward_usd, 2),
        "net_risk_usd": round(net_risk_usd, 2),
        "net_rr": round(net_rr, 3),
        "min_net_rr": eff_min_net_rr,
    }

    if not liq_chk["allowed"]:
        result.update({
            "allowed": False,
            "rule": "ORB_LIQUIDITY_FLOOR",
            "metric": liq_chk.get("metric"),
            "limit": liq_chk.get("limit"),
            "rejection_reason": liq_chk["rejection_reason"],
        })
        return result

    if rt_bps > eff_max_rt_bps:
        result.update({
            "allowed": False,
            "rule": "ORB_TCA_FRICTION_CAP",
            "metric": round(rt_bps, 2),
            "limit": eff_max_rt_bps,
            "rejection_reason": (
                f"ORB_TCA_FRICTION_CAP: {sym} est. round-trip TCA {rt_bps:.2f} bps (${rt_usd:,.2f}) "
                f"> {eff_max_rt_bps:.1f} bps ceiling."
            ),
        })
        return result

    if friction_reward_ratio > eff_max_reward_share:
        pct_str = f"{friction_reward_ratio * 100.0:.1f}%" if math.isfinite(friction_reward_ratio) else "inf%"
        result.update({
            "allowed": False,
            "rule": "ORB_TCA_FRICTION_CAP",
            "metric": result["friction_to_reward_pct"],
            "limit": result["max_friction_reward_pct"],
            "rejection_reason": (
                f"ORB_TCA_FRICTION_CAP: {sym} round-trip TCA ${rt_usd:,.2f} consumes {pct_str} "
                f"of expected reward ${gross_reward_usd:,.2f} (> {eff_max_reward_share * 100.0:.0f}% cap)."
            ),
        })
        return result

    if net_rr < eff_min_net_rr:
        result.update({
            "allowed": False,
            "rule": "ORB_TCA_FRICTION_CAP",
            "metric": round(net_rr, 3),
            "limit": eff_min_net_rr,
            "rejection_reason": (
                f"ORB_TCA_FRICTION_CAP: {sym} net R:R after TCA friction {net_rr:.2f}x "
                f"< {eff_min_net_rr:.2f}x minimum."
            ),
        })
        return result

    return result

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_CONFIG_PATH = os.path.join(PROJECT_DIR, "journal", "auto_pilot_config.json")
DEFAULT_STATE_PATH = os.path.join(PROJECT_DIR, "journal", "auto_pilot_state.json")
DEFAULT_LOG_PATH = os.path.join(PROJECT_DIR, "journal", "auto_pilot_log.jsonl")
DEFAULT_DAEMON_STATUS_PATH = os.path.join(PROJECT_DIR, "journal", "fast_daemon_status.json")
DEFAULT_DAEMON_PID_LOCK_PATH = os.path.join(PROJECT_DIR, "journal", "fast_daemon.pid.lock")
DEFAULT_DAEMON_STOP_FLAG_PATH = os.path.join(PROJECT_DIR, "journal", "fast_daemon.stop")
DEFAULT_DYNAMIC_WATCHLIST_PATH = os.path.join(PROJECT_DIR, "journal", "dynamic_watchlist.json")
DEFAULT_IN_CONFIG_PATH = os.path.join(PROJECT_DIR, "journal", "auto_pilot_config_in.json")
DEFAULT_IN_STATE_PATH = os.path.join(PROJECT_DIR, "journal", "auto_pilot_state_in.json")
DEFAULT_IN_LOG_PATH = os.path.join(PROJECT_DIR, "journal", "auto_pilot_log_in.jsonl")
DEFAULT_IN_DAEMON_STATUS_PATH = os.path.join(PROJECT_DIR, "journal", "fast_daemon_status_in.json")
DEFAULT_IN_DAEMON_PID_LOCK_PATH = os.path.join(PROJECT_DIR, "journal", "fast_daemon_in.pid.lock")
DEFAULT_IN_DAEMON_STOP_FLAG_PATH = os.path.join(PROJECT_DIR, "journal", "fast_daemon_in.stop")
DEFAULT_IN_DYNAMIC_WATCHLIST_PATH = os.path.join(PROJECT_DIR, "journal", "dynamic_watchlist_in.json")
DEFAULT_IN_AI_CACHE_PATH = os.path.join(PROJECT_DIR, "journal", "ai_committee_cache_in.json")
DEFAULT_MACRO_PARQUET_PATH = os.path.join(PROJECT_DIR, "data", "lake", "macro_daily.parquet")
SIDECAR_LOG_PATH = os.getenv("MERIDIAN_SIDECAR_LOG_PATH", "")

IST_TZ = ZoneInfo("Asia/Kolkata")
ET_TZ = ZoneInfo("America/New_York")

CORE_BENCHMARK_SYMBOLS = {"SPY", "QQQ", "IWM", "GLD", "TLT"}
CORE_IN_BENCHMARK_SYMBOLS = {"NIFTYBEES.NS", "BANKBEES.NS", "GOLDBEES.NS", "^NSEI"}

DEFAULT_IN_LONG_CANDIDATES = [
    # Large-Cap Nifty 50 Leaders & Liquid NSE Equities
    "RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "ICICIBANK.NS", "INFY.NS",
    "BHARTIARTL.NS", "SBIN.NS", "LT.NS", "ITC.NS", "HINDUNILVR.NS",
    "AXISBANK.NS", "KOTAKBANK.NS", "BAJFINANCE.NS", "MARUTI.NS", "M&M.NS",
    "SUNPHARMA.NS", "TITAN.NS", "NTPC.NS", "POWERGRID.NS", "TATASTEEL.NS",
    "WIPRO.NS", "HCLTECH.NS", "TECHM.NS", "ADANIENT.NS", "ADANIPORTS.NS",
    "HAL.NS", "BEL.NS", "TRENT.NS", "ULTRACEMCO.NS", "ASIANPAINT.NS",
    "COALINDIA.NS", "ONGC.NS", "CIPLA.NS",
    # Indian Index & Sector ETFs
    "NIFTYBEES.NS", "BANKBEES.NS", "ITBEES.NS", "GOLDBEES.NS",
]
DEFAULT_IN_SHORT_CANDIDATES = [
    "BANDHANBNK.NS", "IDEA.NS", "INDUSINDBK.NS", "TATACHEM.NS",
    "ASIANPAINT.NS", "ADANIGREEN.NS", "PAYTM.NS", "DELHIVERY.NS",
]


def get_auto_pilot_paths(market_region: str = "US") -> Dict[str, str]:
    """Return isolated runtime config, state, log, AI cache, watchlist, and daemon paths per market region."""
    reg = (market_region or "US").strip().upper()
    if reg == "IN":
        return {
            "market_region": "IN",
            "config_path": DEFAULT_IN_CONFIG_PATH,
            "state_path": DEFAULT_IN_STATE_PATH,
            "log_path": DEFAULT_IN_LOG_PATH,
            "ai_cache_path": DEFAULT_IN_AI_CACHE_PATH,
            "dynamic_watchlist_path": DEFAULT_IN_DYNAMIC_WATCHLIST_PATH,
            "daemon_status_path": DEFAULT_IN_DAEMON_STATUS_PATH,
            "daemon_pid_lock_path": DEFAULT_IN_DAEMON_PID_LOCK_PATH,
            "daemon_stop_flag_path": DEFAULT_IN_DAEMON_STOP_FLAG_PATH,
        }
    return {
        "market_region": "US",
        "config_path": DEFAULT_CONFIG_PATH,
        "state_path": DEFAULT_STATE_PATH,
        "log_path": DEFAULT_LOG_PATH,
        "ai_cache_path": DEFAULT_AI_CACHE_PATH,
        "dynamic_watchlist_path": DEFAULT_DYNAMIC_WATCHLIST_PATH,
        "daemon_status_path": DEFAULT_DAEMON_STATUS_PATH,
        "daemon_pid_lock_path": DEFAULT_DAEMON_PID_LOCK_PATH,
        "daemon_stop_flag_path": DEFAULT_DAEMON_STOP_FLAG_PATH,
    }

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

from tools.autopilot_mc import (  # noqa: E402
    _MC_NOISE_BANK,  # noqa: F401
    _get_mc_noise_bank,  # noqa: F401
    calibrate_mc_params_from_closes,
    run_zero_latency_mc_batch,
    simulate_portfolio_monte_carlo,  # noqa: F401
)
from tools.autopilot_technicals import (  # noqa: E402
    compute_technical_indicators,
    summarize_chart_signal,
)


@dataclass
class AutoPilotConfig:
    market_region: str = "US"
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
    dry_run_mode: bool = False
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
    mirror_to_kite_dry_run: bool = True
    _extra_fields: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def default_for_region(cls, market_region: str = "US") -> "AutoPilotConfig":
        """Build region-calibrated AutoPilotConfig defaults (`US` USD vs `IN` INR)."""
        reg = (market_region or "US").strip().upper()
        if reg == "IN":
            return cls(
                market_region="IN",
                mirror_to_alpaca=False,
                use_alpaca_bracket_orders=False,
                mirror_to_kite_dry_run=True,
                cash_reserve_usd=100_000.0,
                min_deploy_buffer_usd=25_000.0,
                min_order_usd=15_000.0,
                equity_stop_loss_pct=10.0,
                equity_take_profit_pct=25.0,
                trailing_activation_pct=10.0,
            )
        return cls(market_region="US")

    @classmethod
    def from_dict(cls, raw: Optional[Dict[str, Any]]) -> "AutoPilotConfig":
        if not raw:
            return cls()
        known = {k for k in cls.__dataclass_fields__ if k != "_extra_fields"}
        valid = {k: v for k, v in raw.items() if k in known}
        if "market_region" in valid:
            reg = str(valid["market_region"] or "US").strip().upper()
            valid["market_region"] = reg if reg in ("US", "IN") else "US"
        extras = {k: v for k, v in raw.items() if k not in known and k != "_extra_fields"}
        if isinstance(raw.get("_extra_fields"), dict):
            extras = {**raw["_extra_fields"], **extras}
        return cls(**valid, _extra_fields=extras)

    def to_dict(self) -> Dict[str, Any]:
        core = {k: v for k, v in asdict(self).items() if k != "_extra_fields"}
        return {**self._extra_fields, **core}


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
    if cfg.enable_ai_committee_gate and cand_map and bias == "SHORT":
        if cand_verdict in ("", "UNREVIEWED") and trend != "DOWNTREND":
            failures.append("AI Committee has not reviewed non-downtrend SHORT setup")
        elif cand_verdict == "CAUTION" and trend != "DOWNTREND":
            failures.append("AI Committee CAUTION blocks non-downtrend SHORT setup")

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
            if cfg.enable_ai_committee_gate and cand_map and cand_verdict in ("", "UNREVIEWED", "CAUTION"):
                bypass_gaps.append(f"AI Committee verdict ({cand_verdict or 'UNREVIEWED'}) blocks SHORT bypass")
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

    dt = (now_et or datetime.datetime.now(ET_TZ)).astimezone(ET_TZ)
    if not is_nyse_trading_day(dt.date()):
        return False
    t = dt.time()
    return datetime.time(9, 30) <= t <= nyse_session_close_time(dt.date())


def is_indian_market_open(now_ist: Optional[datetime.datetime] = None) -> bool:
    """Return True during regular Indian NSE/BSE equity session (trading days, 09:15 to 15:30 IST)."""
    from tools.market_calendar import is_nse_trading_day, nse_session_close_time

    dt = (now_ist or datetime.datetime.now(IST_TZ)).astimezone(IST_TZ)
    if not is_nse_trading_day(dt.date()):
        return False
    t = dt.time()
    return datetime.time(9, 15) <= t <= nse_session_close_time(dt.date())


def is_market_open(market_region: str = "US", now: Optional[datetime.datetime] = None) -> bool:
    """Region-aware market session check (`US` NYSE ET vs `IN` NSE IST)."""
    if (market_region or "US").strip().upper() == "IN":
        return is_indian_market_open(now)
    return is_us_market_open(now)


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


def load_auto_pilot_config(
    config_path: str = DEFAULT_CONFIG_PATH,
    market_region: Optional[str] = None,
) -> AutoPilotConfig:
    data = _read_json_dict(config_path)
    if data is not None:
        try:
            return AutoPilotConfig.from_dict(data)
        except Exception:
            pass
    eff_reg = (market_region or ("IN" if os.path.basename(config_path) == os.path.basename(DEFAULT_IN_CONFIG_PATH) else "US")).strip().upper()
    return AutoPilotConfig.default_for_region(eff_reg)


def _atomic_write_json(
    path: str,
    payload: Any,
    *,
    allow_inplace_fallback: bool = False,
) -> None:
    """Atomically write JSON via unified `tools.file_io`, preserving `os.replace` / `time.sleep` seams."""
    atomic_write_json(
        path,
        payload,
        replace_fn=os.replace,
        sleep_fn=time.sleep,
        allow_inplace_fallback=allow_inplace_fallback,
    )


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
    cleaned.setdefault("daily_equity_history", {})
    cleaned.setdefault("peak_equity", 0.0)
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
        data.setdefault("daily_equity_history", {})
        data.setdefault("peak_equity", 0.0)
        return data
    return {
        "high_water_marks": {},
        "mc_stats_cache": {},
        "daily_circuit_breakers": {},
        "symbol_exit_timestamps": {},
        "symbol_daily_entries": {},
        "daily_equity_history": {},
        "peak_equity": 0.0,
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


def load_dynamic_watchlist(
    path: str = DEFAULT_DYNAMIC_WATCHLIST_PATH,
    market_region: str = "US",
) -> Dict[str, Any]:
    """Load the self-revising dynamic watchlist state from JSON."""
    reg = (market_region or ("IN" if os.path.basename(path) == os.path.basename(DEFAULT_IN_DYNAMIC_WATCHLIST_PATH) else "US")).strip().upper()
    def_longs = DEFAULT_IN_LONG_CANDIDATES if reg == "IN" else DEFAULT_LONG_CANDIDATES
    def_shorts = DEFAULT_IN_SHORT_CANDIDATES if reg == "IN" else DEFAULT_SHORT_CANDIDATES
    data = _read_json_dict(path)
    if data is not None:
        data.setdefault("longs", list(def_longs))
        data.setdefault("shorts", list(def_shorts))
        data.setdefault("ticker_stats", {})
        data.setdefault("last_discovery_ts", 0.0)
        data.setdefault("last_revision_et", None)
        return data
    return {
        "longs": list(def_longs),
        "shorts": list(def_shorts),
        "ticker_stats": {},
        "last_discovery_ts": 0.0,
        "last_revision_et": None,
    }


def save_dynamic_watchlist(payload: Dict[str, Any], path: str = DEFAULT_DYNAMIC_WATCHLIST_PATH) -> None:
    _atomic_write_json(path, payload)


def _is_india_market_symbol(sym: str) -> bool:
    """Detect Indian/Zerodha Kite symbols (NSE:, BSE:, NFO:, MCX:, .NS, .BO, ^NSEI, etc.) to keep US AutoPilot isolated."""
    s = str(sym or "").strip().upper()
    if not s:
        return False
    try:
        from tools.india_market import is_india_symbol
        if is_india_symbol(s):
            return True
    except Exception:
        pass
    if ":" in s:
        exch = s.split(":", 1)[0]
        if exch in {"NSE", "BSE", "NFO", "BFO", "MCX", "CDS", "BCD", "NCO"}:
            return True
    return s.endswith((".NS", ".BO")) or s in {"^NSEI", "^NSEBANK", "^BSESN", "^INDIAVIX"}


def validate_order_preflight(
    symbol: str,
    side: str,
    quantity: float,
    spot_price: float,
    stop_loss_price: Optional[float] = None,
    take_profit_price: Optional[float] = None,
) -> Tuple[bool, str]:
    """
    Kite-CLI-inspired local pre-flight order validation before touching any broker network API.
    Prevents Indian/Kite symbol bleed into US Alpaca, non-finite prices, and inverted bracket legs.
    """
    raw_sym = str(symbol or "").strip().upper()
    if not raw_sym:
        return False, "Order symbol is empty."
    if _is_india_market_symbol(raw_sym):
        return False, f"Symbol {raw_sym} belongs to Indian markets (Zerodha Kite) and is isolated from US AutoPortfolioManager."
    norm_side = str(side or "").strip().upper()
    if norm_side not in {"BUY", "SELL"}:
        return False, f"Invalid order side: {side!r}."
    try:
        qty_val = float(quantity)
        px_val = float(spot_price)
    except (TypeError, ValueError):
        return False, "Order quantity and spot price must be numeric."
    if not (math.isfinite(qty_val) and qty_val >= 1.0):
        return False, f"Invalid order quantity: {quantity}."
    if not (math.isfinite(px_val) and px_val > 0.0):
        return False, f"Invalid spot price: {spot_price}."

    sl = float(stop_loss_price) if stop_loss_price is not None and float(stop_loss_price) > 0 else None
    tp = float(take_profit_price) if take_profit_price is not None and float(take_profit_price) > 0 else None
    if sl is not None and not math.isfinite(sl):
        return False, "Stop-loss price must be finite."
    if tp is not None and not math.isfinite(tp):
        return False, "Take-profit price must be finite."
    if norm_side == "BUY":
        if sl is not None and sl >= px_val:
            return False, f"BUY stop-loss ({sl:.2f}) must be below spot ({px_val:.2f})."
        if tp is not None and tp <= px_val:
            return False, f"BUY take-profit ({tp:.2f}) must be above spot ({px_val:.2f})."
    else:
        if sl is not None and sl <= px_val:
            return False, f"SELL stop-loss ({sl:.2f}) must be above spot ({px_val:.2f})."
        if tp is not None and tp >= px_val:
            return False, f"SELL take-profit ({tp:.2f}) must be below spot ({px_val:.2f})."
    return True, "OK"


def _is_ambiguous_broker_error(msg: str) -> bool:
    """Detect network/timeout/5xx/unknown-outcome failures where the broker may still have accepted the order."""
    low = str(msg or "").lower()
    tokens = (
        "timeout",
        "timed out",
        "connection",
        "reset",
        "eof",
        "broken pipe",
        "500",
        "502",
        "503",
        "504",
        "bad gateway",
        "service unavailable",
        "outcome: unknown",
        '"outcome": "unknown"',
        "unknown outcome",
    )
    return any(tok in low for tok in tokens)


def _is_us_tradable_symbol(sym: str) -> bool:
    s = str(sym or "").strip().upper()
    if not s or len(s) > 6 or _is_india_market_symbol(s):
        return False
    if ":" in s or "." in s or "=" in s or "^" in s or "/" in s:
        return False
    if "-" in s:
        base, suffix = s.split("-", 1)
        return 1 <= len(base) <= 5 and base.isalpha() and len(suffix) == 1 and suffix.isalpha()
    return s.isalpha()


def _is_in_tradable_symbol(sym: str) -> bool:
    s = str(sym or "").strip().upper()
    if not s or "=" in s or "/" in s:
        return False
    if s.startswith("^"):
        return s in {"^NSEI", "^NSEBANK", "^CNXIT", "^BSESN"}
    if s.endswith((".NS", ".BO")):
        base = s[:-3]
        return 1 <= len(base) <= 18 and bool(re.fullmatch(r"[A-Z0-9&-]+", base))
    return False


def _is_tradable_symbol_for_region(sym: str, market_region: str = "US") -> bool:
    if (market_region or "US").strip().upper() == "IN":
        return _is_in_tradable_symbol(sym)
    return _is_us_tradable_symbol(sym)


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


def _load_external_watchlist_symbols(market_region: str = "US") -> List[str]:
    """Pull user-saved symbols from journal/watchlist.json and watchlist.txt filtered by market region."""
    out: List[str] = []
    try:
        from tools.ticker_search import load_saved_watchlist
        for s in load_saved_watchlist():
            su = str(s or "").strip().upper()
            if _is_tradable_symbol_for_region(su, market_region):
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
                    if _is_tradable_symbol_for_region(sym, market_region):
                        out.append(sym)
        except Exception:
            pass
    return list(dict.fromkeys(out))


def discover_live_market_movers(
    max_per_bucket: int = 8,
    market_region: str = "US",
) -> Dict[str, List[str]]:
    """
    Best-effort live discovery of liquid market movers (`US` via yfinance screeners,
    `IN` via Kite CLI quotes with yfinance `.NS` batch mover fallback). Never raises.
    """
    gainers: List[str] = []
    losers: List[str] = []
    if (market_region or "US").strip().upper() == "IN":
        try:
            from tools.kite_client import KiteClient
            kc = KiteClient()
            if kc.is_authenticated():
                k_quotes = kc.get_quotes(DEFAULT_IN_LONG_CANDIDATES)
                scored_k: List[Tuple[float, str]] = []
                for sym, q in k_quotes.items():
                    last_px = float(q.get("last_price") or 0.0)
                    prev_c = float(q.get("close") or 0.0)
                    vol = float(q.get("volume") or 0.0)
                    if last_px >= 50.0 and prev_c > 0 and vol >= 100_000:
                        chg = (last_px - prev_c) / prev_c
                        scored_k.append((chg, sym))
                if scored_k:
                    scored_k.sort(key=lambda x: x[0], reverse=True)
                    gainers = [s for chg, s in scored_k[:max_per_bucket] if chg > -0.02]
                    losers = [s for chg, s in reversed(scored_k[-max_per_bucket:]) if chg < 0.0]
                    return {"longs": gainers, "shorts": losers}
        except Exception:
            pass

        try:
            frames = batch_fetch_ohlcv(DEFAULT_IN_LONG_CANDIDATES, period="5d", interval="1d", ttl_seconds=60.0)
            scored_yf: List[Tuple[float, str]] = []
            for sym, df in frames.items():
                if df is None or len(df) < 2 or "Close" not in df.columns:
                    continue
                closes = df["Close"].dropna()
                if len(closes) < 2:
                    continue
                prev_c = float(closes.iloc[-2])
                last_c = float(closes.iloc[-1])
                vol = float(df["Volume"].dropna().iloc[-1]) if "Volume" in df.columns and not df["Volume"].dropna().empty else 0.0
                if prev_c > 0 and last_c >= 50.0 and vol >= 100_000:
                    scored_yf.append(((last_c - prev_c) / prev_c, sym))
            scored_yf.sort(key=lambda x: x[0], reverse=True)
            gainers = [s for chg, s in scored_yf[:max_per_bucket]]
            losers = [s for chg, s in reversed(scored_yf[-max_per_bucket:]) if chg < 0.0]
        except Exception:
            pass
        return {"longs": list(dict.fromkeys(gainers)), "shorts": list(dict.fromkeys(losers))}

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
    _atomic_write_json(status_path, status, allow_inplace_fallback=True)


def _append_log_record(record: Dict[str, Any], log_path: str = DEFAULT_LOG_PATH) -> None:
    targets = [log_path]
    if SIDECAR_LOG_PATH and os.path.normpath(os.path.abspath(log_path)) == os.path.normpath(os.path.abspath(DEFAULT_LOG_PATH)):
        targets.append(SIDECAR_LOG_PATH)
    for path in targets:
        try:
            append_jsonl_rotating(path, record)
        except Exception:
            pass


def read_recent_auto_logs(limit: int = 20, log_path: str = DEFAULT_LOG_PATH) -> List[Dict[str, Any]]:
    target = log_path if os.path.isfile(log_path) else SIDECAR_LOG_PATH
    if not target or not os.path.isfile(target) or limit <= 0:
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
        config_path: Optional[str] = None,
        state_path: Optional[str] = None,
        log_path: Optional[str] = None,
        ai_cache_path: Optional[str] = None,
        desk_v2_config: Optional[DeskV2Config] = None,
        desk_v2_config_path: Optional[str] = None,
        blocked_trades_log_path: Optional[str] = None,
        shadow_trades_log_path: Optional[str] = None,
        alert_dispatcher: Any = None,
        risk_engine: Optional[PortfolioRiskEngine] = None,
        risk_config: Optional[PortfolioRiskConfig] = None,
        macro_parquet_path: Optional[str] = None,
        market_region: Optional[str] = None,
    ):
        resolved_region = (
            market_region
            or getattr(engine, "market_region", None)
            or ("IN" if (config_path and os.path.basename(config_path) == os.path.basename(DEFAULT_IN_CONFIG_PATH)) else "US")
        ).strip().upper()
        self.market_region = resolved_region if resolved_region in ("US", "IN") else "US"
        reg_paths = get_auto_pilot_paths(self.market_region)
        self.engine = engine or get_paper_trading_engine(market_region=self.market_region)
        self.config_path = config_path or reg_paths["config_path"]
        self.state_path = state_path or reg_paths["state_path"]
        self.log_path = log_path or reg_paths["log_path"]
        self.scanner = AlgoOpportunityScanner()
        self.gs_quant = GsQuantBridge()
        resolved_ai_cache = ai_cache_path or (
            reg_paths["ai_cache_path"]
            if self.state_path == reg_paths["state_path"]
            else os.path.join(os.path.dirname(self.state_path), "ai_committee_cache.json")
        )
        self.ai_committee = AIPortfolioCommittee(cache_path=resolved_ai_cache)
        self.dynamic_watchlist_path = (
            reg_paths["dynamic_watchlist_path"]
            if self.state_path == reg_paths["state_path"]
            else os.path.join(os.path.dirname(self.state_path), "dynamic_watchlist.json")
        )
        self._desk_v2_config_override = desk_v2_config
        self.desk_v2_config_path = desk_v2_config_path or str(DEFAULT_DESK_V2_CONFIG_PATH)
        self.blocked_trades_log_path = blocked_trades_log_path or (
            str(DEFAULT_BLOCKED_TRADES_LOG_PATH)
            if self.state_path == reg_paths["state_path"] and self.market_region == "US"
            else os.path.join(os.path.dirname(self.state_path), f"blocked_trades{'_in' if self.market_region == 'IN' else ''}.jsonl")
        )
        self.shadow_trades_log_path = shadow_trades_log_path or (
            str(DEFAULT_SHADOW_TRADES_LOG_PATH)
            if self.state_path == reg_paths["state_path"] and self.market_region == "US"
            else os.path.join(os.path.dirname(self.state_path), f"shadow_trades{'_in' if self.market_region == 'IN' else ''}.jsonl")
        )
        self.alert_dispatcher = alert_dispatcher
        self._last_macro_signals: Dict[str, Dict[str, Any]] = {}
        self.macro_parquet_path = macro_parquet_path or DEFAULT_MACRO_PARQUET_PATH
        if risk_engine is not None:
            self.risk_engine = risk_engine
            self._explicit_risk_engine = True
        elif risk_config is not None:
            self.risk_engine = PortfolioRiskEngine(risk_config)
            self._explicit_risk_engine = True
        else:
            init_cfg = self.get_config()
            init_vol = max(0.01, min(2.0, float(getattr(init_cfg, "target_annual_vol_pct", 25.0) or 25.0) / 100.0))
            init_lev = max(0.01, min(5.0, float(getattr(init_cfg, "max_leverage_ratio", 1.0) or 1.0)))
            self.risk_engine = PortfolioRiskEngine(
                PortfolioRiskConfig(
                    target_ann_vol=init_vol,
                    max_leverage=init_lev,
                    max_net_exposure=init_lev,
                )
            )
            self._explicit_risk_engine = False
        self._managed_risk_engine = self.risk_engine
        self._last_synced_vol = float(self.risk_engine.config.target_ann_vol)
        self._last_synced_lev = float(self.risk_engine.config.max_leverage)
        self._last_synced_net = self.risk_engine.config.max_net_exposure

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

    def get_portfolio_risk_engine(self, cfg: Optional[AutoPilotConfig] = None) -> PortfolioRiskEngine:
        """Return the unified PortfolioRiskEngine, syncing AutoPilotConfig caps unless explicitly overridden."""
        if self._explicit_risk_engine or self.risk_engine is not self._managed_risk_engine:
            return self.risk_engine
        if cfg is not None:
            cfg_vol = max(0.01, min(2.0, float(getattr(cfg, "target_annual_vol_pct", 25.0) or 25.0) / 100.0))
            cfg_lev = max(0.01, min(5.0, float(getattr(cfg, "max_leverage_ratio", 1.0) or 1.0)))
            if abs(float(self.risk_engine.config.target_ann_vol) - self._last_synced_vol) < 1e-9:
                self.risk_engine.config.target_ann_vol = cfg_vol
                self._last_synced_vol = cfg_vol
            if abs(float(self.risk_engine.config.max_leverage) - self._last_synced_lev) < 1e-9:
                self.risk_engine.config.max_leverage = cfg_lev
                self._last_synced_lev = cfg_lev
            if self.risk_engine.config.max_net_exposure == self._last_synced_net:
                self.risk_engine.config.max_net_exposure = cfg_lev
                self._last_synced_net = cfg_lev
        return self.risk_engine

    def _load_t1_macro_snapshot(
        self,
        *,
        now_et: Optional[datetime.datetime] = None,
        use_as_of_cutoff: bool = False,
        macro_snapshot_override: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Load strictly t-1 lagged VIXCLS / T10Y2Y snapshot from macro_daily.parquet (read-only)."""
        if macro_snapshot_override is not None:
            return dict(macro_snapshot_override)
        as_of = now_et.date() if (use_as_of_cutoff and now_et is not None) else None
        return load_t1_macro_snapshot(self.macro_parquet_path, as_of_date=as_of)

    @staticmethod
    def _update_and_build_equity_curve(
        pf_state: Dict[str, Any],
        ap_state: Optional[Dict[str, Any]],
        now_et: datetime.datetime,
    ) -> List[float]:
        """Update daily equity history in ap_state (in-memory) and return curve for drawdown CB."""
        total_eq = float(pf_state.get("total_equity") or 0.0)
        initial_cash = float(pf_state.get("initial_cash") or total_eq or 0.0)
        explicit_curve = pf_state.get("equity_curve")
        if isinstance(explicit_curve, (list, tuple)) and len(explicit_curve) >= 2:
            cleaned = [float(v) for v in explicit_curve if v is not None and float(v) > 0.0]
            if len(cleaned) >= 2:
                if total_eq > 0.0 and abs(cleaned[-1] - total_eq) > 0.01:
                    cleaned.append(round(total_eq, 2))
                return cleaned

        today_key = now_et.date().isoformat()
        if ap_state is not None:
            raw_hist = dict(ap_state.get("daily_equity_history") or {})
            if total_eq > 0.0:
                raw_hist[today_key] = round(total_eq, 2)
                if len(raw_hist) > 252:
                    for old_k in sorted(raw_hist.keys())[:-252]:
                        raw_hist.pop(old_k, None)
            ap_state["daily_equity_history"] = raw_hist
            prev_peak = float(ap_state.get("peak_equity") or 0.0)
            peak_eq = max([prev_peak, initial_cash, total_eq] + [float(v) for v in raw_hist.values()])
            ap_state["peak_equity"] = round(peak_eq, 2)
        else:
            raw_hist = {}
            peak_eq = max(initial_cash, total_eq)

        prior_pts = [
            float(raw_hist[d])
            for d in sorted(raw_hist.keys())
            if d < today_key and float(raw_hist[d]) > 0.0
        ]
        if prior_pts:
            if total_eq > 0.0:
                curve = prior_pts + [round(total_eq, 2)]
            else:
                curve = prior_pts
            if peak_eq > max(curve) + 0.01:
                curve = [round(peak_eq, 2)] + curve
            return curve

        cb_store = (ap_state or {}).get("daily_circuit_breakers") or {}
        day_start_eq = float(cb_store.get("start_equity") or initial_cash or total_eq or 0.0)
        curve_pts: List[float] = []

        def _append_unique(val: float) -> None:
            rval = round(val, 2)
            if rval > 0.0 and (not curve_pts or abs(curve_pts[-1] - rval) > 0.01):
                curve_pts.append(rval)

        if peak_eq > max(day_start_eq, total_eq) + 0.01:
            _append_unique(peak_eq)
        if initial_cash > 0.0 and abs(day_start_eq - initial_cash) > 0.01:
            _append_unique(initial_cash)
        if day_start_eq > 0.0:
            _append_unique(day_start_eq)
        if total_eq > 0.0:
            _append_unique(total_eq)
        return curve_pts

    @staticmethod
    def _collect_asset_vols_and_corr(
        positions: Sequence[Dict[str, Any]],
        ap_state: Optional[Dict[str, Any]],
        *,
        candidate_op: Optional[Dict[str, Any]] = None,
        daily_ohlcv_map: Optional[Dict[str, pd.DataFrame]] = None,
    ) -> Tuple[Dict[str, float], Optional[float], Optional[pd.DataFrame]]:
        """Collect annualized volatilities and optional empirical return correlation matrix."""
        vols: Dict[str, float] = {}
        mc_cache = (ap_state or {}).get("mc_stats_cache") or {}

        def _vol_from_df(df: Optional[pd.DataFrame]) -> Optional[float]:
            if isinstance(df, pd.DataFrame) and len(df) >= 15 and "Close" in df.columns:
                rets = pd.to_numeric(df["Close"], errors="coerce").dropna().pct_change().dropna()
                if len(rets) >= 10:
                    std_d = float(rets.tail(60).std(ddof=1))
                    if np.isfinite(std_d) and std_d > 0.0:
                        return float(std_d * math.sqrt(252.0))
            return None

        for pos in positions:
            p_sym = str(pos.get("symbol") or "").strip().upper()
            if not p_sym or p_sym in vols:
                continue
            p_vol = float(pos.get("volatility") or (pos.get("option_meta") or {}).get("volatility") or 0.0)
            if p_vol > 0.0:
                vols[p_sym] = p_vol
                continue
            if daily_ohlcv_map and p_sym in daily_ohlcv_map:
                df_v = _vol_from_df(daily_ohlcv_map.get(p_sym))
                if df_v is not None:
                    vols[p_sym] = df_v
                    continue
            with _CACHE_LOCK:
                sig_cached = dict(_LAST_SIGNAL_CACHE.get(p_sym) or {})
            if float(sig_cached.get("gs_vol_pct") or 0.0) > 0.0:
                vols[p_sym] = float(sig_cached["gs_vol_pct"]) / 100.0
                continue
            if float(sig_cached.get("realized_ann_vol") or 0.0) > 0.0:
                vols[p_sym] = float(sig_cached["realized_ann_vol"])
                continue
            if float(sig_cached.get("atr14") or 0.0) > 0.0 and float(sig_cached.get("last_close") or 0.0) > 0.0:
                vols[p_sym] = (float(sig_cached["atr14"]) / float(sig_cached["last_close"])) * math.sqrt(252.0)
                continue
            sig_d = float((mc_cache.get(p_sym) or {}).get("sigma_daily") or 0.0)
            if sig_d > 0.0:
                vols[p_sym] = sig_d * math.sqrt(252.0)

        cand_vol: Optional[float] = None
        cand_sym = ""
        if isinstance(candidate_op, dict):
            cand_sym = str(candidate_op.get("ticker") or "").strip().upper()
            if float(candidate_op.get("gs_vol_pct") or 0.0) > 0.0:
                cand_vol = float(candidate_op["gs_vol_pct"]) / 100.0
            elif float(candidate_op.get("atr14") or 0.0) > 0.0 and float(candidate_op.get("spot_price") or 0.0) > 0.0:
                cand_vol = (float(candidate_op["atr14"]) / float(candidate_op["spot_price"])) * math.sqrt(252.0)
            elif cand_sym and float((mc_cache.get(cand_sym) or {}).get("sigma_daily") or 0.0) > 0.0:
                cand_vol = float(mc_cache[cand_sym]["sigma_daily"]) * math.sqrt(252.0)
            elif cand_sym and daily_ohlcv_map and cand_sym in daily_ohlcv_map:
                cand_vol = _vol_from_df(daily_ohlcv_map.get(cand_sym))
            if cand_sym and cand_vol is not None and cand_vol > 0.0:
                vols[cand_sym] = cand_vol

        corr_df: Optional[pd.DataFrame] = None
        if daily_ohlcv_map:
            syms = sorted({str(p.get("symbol") or "").strip().upper() for p in positions if p.get("symbol")} | ({cand_sym} if cand_sym else set()))
            ret_series: Dict[str, pd.Series] = {}
            for s in syms:
                df_s = daily_ohlcv_map.get(s)
                if isinstance(df_s, pd.DataFrame) and len(df_s) >= 20 and "Close" in df_s.columns:
                    r_s = pd.to_numeric(df_s["Close"], errors="coerce").dropna().pct_change().dropna().tail(60)
                    if len(r_s) >= 15:
                        ret_series[s] = r_s
            if len(ret_series) >= 2:
                aligned = pd.DataFrame(ret_series).dropna()
                if len(aligned) >= 15:
                    corr_df = aligned.corr().fillna(0.0)

        return vols, cand_vol, corr_df

    def build_portfolio_risk_telemetry(
        self,
        pf_state: Optional[Dict[str, Any]] = None,
        *,
        ap_state: Optional[Dict[str, Any]] = None,
        cfg: Optional[AutoPilotConfig] = None,
        now_et: Optional[datetime.datetime] = None,
        use_as_of_cutoff: bool = False,
        macro_snapshot_override: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build PortfolioRiskEngine telemetry for the current portfolio & t-1 macro regime."""
        eff_cfg = cfg or self.get_config()
        port_engine = self.get_portfolio_risk_engine(eff_cfg)
        state = pf_state if pf_state is not None else self.engine.load_portfolio()
        eff_now = (now_et or datetime.datetime.now(ZoneInfo("America/New_York"))).astimezone(ZoneInfo("America/New_York"))
        eff_ap = ap_state if ap_state is not None else load_auto_pilot_state(self.state_path)
        eq_curve = self._update_and_build_equity_curve(state, eff_ap, eff_now)
        macro_snap = self._load_t1_macro_snapshot(
            now_et=eff_now,
            use_as_of_cutoff=use_as_of_cutoff,
            macro_snapshot_override=macro_snapshot_override,
        )
        desk_payload = {
            "equity": float(state.get("total_equity") or 0.0),
            "cash": float(state.get("cash_balance") or 0.0),
            "initial_cash": float(state.get("initial_cash") or 0.0),
            "equity_curve": eq_curve,
            "positions": list(state.get("positions") or []),
        }
        return port_engine.build_risk_telemetry(desk_payload, macro_snapshot=macro_snap)

    def get_active_candidate_universe(self, cfg: Optional[AutoPilotConfig] = None) -> Tuple[List[str], List[str], Dict[str, Any]]:
        """
        Build the active long/short candidate lists by combining:
        1. Persisted self-revised dynamic watchlist
        2. User watchlists (journal/watchlist.json + watchlist.txt)
        3. Region-specific baseline (`US` vs `IN` NSE/BSE) & periodic live market movers
        """
        cfg = cfg or self.get_config()
        reg = (getattr(cfg, "market_region", None) or self.market_region or "US").strip().upper()
        core_bench = CORE_IN_BENCHMARK_SYMBOLS if reg == "IN" else CORE_BENCHMARK_SYMBOLS
        def_longs = DEFAULT_IN_LONG_CANDIDATES if reg == "IN" else DEFAULT_LONG_CANDIDATES
        def_shorts = DEFAULT_IN_SHORT_CANDIDATES if reg == "IN" else DEFAULT_SHORT_CANDIDATES

        if not getattr(cfg, "enable_dynamic_watchlist", True):
            return list(def_longs), list(def_shorts), {"enabled": False, "market_region": reg}

        dw = load_dynamic_watchlist(self.dynamic_watchlist_path, market_region=reg)
        now_ts = time.time()
        refresh_sec = max(60.0, float(getattr(cfg, "watchlist_refresh_minutes", 30) or 30) * 60.0)
        last_disc = float(dw.get("last_discovery_ts") or 0.0)

        discovered = {"longs": [], "shorts": []}
        if (now_ts - last_disc) >= refresh_sec:
            if reg == "IN":
                discovered = discover_live_market_movers(max_per_bucket=8, market_region="IN")
            else:
                discovered = discover_live_market_movers(max_per_bucket=8)
            dw["last_discovery_ts"] = now_ts

        news_discovered: List[str] = []
        if getattr(cfg, "enable_news_discovery", True):
            try:
                from tools.google_news_scraper import get_cached_market_news_intel
                known_u = set(def_longs) | set(def_shorts) | set(dw.get("longs") or [])
                news_ttl = max(300.0, float(getattr(cfg, "news_cache_ttl_minutes", 15) or 15) * 60.0)
                n_intel = get_cached_market_news_intel(
                    known_universe=known_u,
                    ttl_seconds=news_ttl,
                    region=reg,
                )
                for sym in (n_intel.get("discovered_tickers") or [])[:12]:
                    su = str(sym or "").strip().upper()
                    if _is_tradable_symbol_for_region(su, reg):
                        news_discovered.append(su)
            except Exception:
                news_discovered = []

        ext_syms = _load_external_watchlist_symbols(market_region=reg)
        max_longs = max(15, int(getattr(cfg, "watchlist_max_long_candidates", 45) or 45))
        max_shorts = max(8, int(getattr(cfg, "watchlist_max_short_candidates", 18) or 18))

        merged_longs = list(dict.fromkeys(
            list(core_bench)
            + ext_syms
            + discovered["longs"]
            + news_discovered
            + [s for s in (dw.get("longs") or []) if _is_tradable_symbol_for_region(s, reg)]
            + list(def_longs)
        ))[:max_longs]

        merged_shorts = list(dict.fromkeys(
            discovered["shorts"]
            + [s for s in (dw.get("shorts") or []) if _is_tradable_symbol_for_region(s, reg)]
            + list(def_shorts)
        ))[:max_shorts]

        if discovered["longs"] or discovered["shorts"] or news_discovered or (now_ts - last_disc) >= refresh_sec:
            dw["longs"] = merged_longs
            dw["shorts"] = merged_shorts
            save_dynamic_watchlist(dw, self.dynamic_watchlist_path)

        return merged_longs, merged_shorts, {
            "enabled": True,
            "market_region": reg,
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

        reg = (getattr(cfg, "market_region", None) or self.market_region or "US").strip().upper()
        core_bench = CORE_IN_BENCHMARK_SYMBOLS if reg == "IN" else CORE_BENCHMARK_SYMBOLS
        def_longs = DEFAULT_IN_LONG_CANDIDATES if reg == "IN" else DEFAULT_LONG_CANDIDATES
        def_shorts = DEFAULT_IN_SHORT_CANDIDATES if reg == "IN" else DEFAULT_SHORT_CANDIDATES

        dw = load_dynamic_watchlist(self.dynamic_watchlist_path, market_region=reg)
        stats = dw.get("ticker_stats") or {}
        open_syms = {
            str(p.get("symbol") or "").upper()
            for p in (portfolio_state or {}).get("positions", [])
            if p.get("symbol")
        }
        protected = set(core_bench) | open_syms | set(_load_external_watchlist_symbols(market_region=reg))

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

            min_vol_thresh = 100_000 if reg == "IN" else 400_000
            st_row = stats.get(sym) or {"misses": 0}
            is_healthy = avg_vol >= min_vol_thresh and (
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
            list(core_bench)
            + [s for _, s in scored_longs]
            + [s for s in (dw.get("longs") or []) if s not in pruned]
            + list(def_longs)
        ))[:max_longs]

        new_shorts = list(dict.fromkeys(
            [s for _, s in scored_shorts]
            + [s for s in (dw.get("shorts") or []) if s not in pruned]
            + list(def_shorts)
        ))[:max_shorts]

        dw["longs"] = new_longs
        dw["shorts"] = new_shorts
        dw["ticker_stats"] = stats
        dw["last_revision_et"] = datetime.datetime.now(IST_TZ if reg == "IN" else ET_TZ).isoformat()
        save_dynamic_watchlist(dw, self.dynamic_watchlist_path)

        return {
            "enabled": True,
            "market_region": reg,
            "revised": True,
            "long_count": len(new_longs),
            "short_count": len(new_shorts),
            "pruned": pruned,
        }

    def broker_doctor(self, cfg: Optional[AutoPilotConfig] = None) -> Dict[str, Any]:
        """
        Kite-CLI-inspired unified health check (`doctor`) for AutoPortfolioManager.
        Verifies US Alpaca Paper readiness, global kill switch, US market clock, dry-run mode,
        and read-only visibility into the isolated Indian/Zerodha Kite integration (credentials redacted).
        """
        active_cfg = cfg or self.get_config()
        from tools.broker_client import is_kill_switch_active
        killed, kill_reason = is_kill_switch_active()

        alpaca_info: Dict[str, Any] = {"configured": False, "ok": False, "mode": "paper"}
        try:
            ap = AlpacaBrokerClient(is_paper=True)
            alpaca_info["configured"] = bool(ap.is_configured)
            if ap.is_configured:
                acct = ap.get_account()
                alpaca_info["ok"] = bool(acct and float(acct.get("equity_usd") or 0.0) >= 0.0)
                alpaca_info["equity_usd"] = float(acct.get("equity_usd") or 0.0)
        except Exception as exc:
            alpaca_info["error"] = str(exc)

        kite_info: Dict[str, Any] = {"installed": False, "session_active": False, "isolated_from_us_autopilot": True}
        try:
            from tools.india_market import HybridIndiaMarketService
            st_in = HybridIndiaMarketService().status()
            kite_info.update({
                "installed": bool(st_in.get("installed", st_in.get("kite_installed"))),
                "session_active": bool(st_in.get("session_active", st_in.get("kite_session_active"))),
                "mode": st_in.get("mode", "yfinance 24/7 Fallback"),
                "ist_market": st_in.get("ist_market", {}),
            })
        except Exception as exc:
            kite_info["error"] = str(exc)

        return {
            "ok": (not killed) and (alpaca_info.get("ok", False) or not active_cfg.mirror_to_alpaca),
            "us_market_open": is_us_market_open(),
            "dry_run_mode": bool(getattr(active_cfg, "dry_run_mode", False)),
            "kill_switch": {"active": killed, "reason": kill_reason},
            "us_broker": alpaca_info,
            "india_kite": kite_info,
            "routing_boundary": "US equities/options/futures -> AutoPortfolioManager + Alpaca Paper; India NSE/BSE/NFO/MCX -> HybridIndiaMarketService + KiteCLIClient (isolated).",
        }

    def get_config(self) -> AutoPilotConfig:
        return load_auto_pilot_config(self.config_path, market_region=self.market_region)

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
                if not float(sig.get("gs_vol_pct") or 0.0) and float(cal.get("sigma_daily") or 0.0) > 0.0:
                    # Keep portfolio vol consistent across environments when gs_quant is unavailable.
                    sig["realized_ann_vol"] = float(cal["sigma_daily"]) * math.sqrt(252.0)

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
        reg = (getattr(cfg, "market_region", None) or self.market_region or "US").strip().upper()
        def_longs = DEFAULT_IN_LONG_CANDIDATES if reg == "IN" else DEFAULT_LONG_CANDIDATES
        def_shorts = DEFAULT_IN_SHORT_CANDIDATES if reg == "IN" else DEFAULT_SHORT_CANDIDATES

        if long_candidates is None and short_candidates is None and ohlcv_daily_map is None and getattr(cfg, "enable_dynamic_watchlist", True):
            longs, shorts, _ = self.get_active_candidate_universe(cfg)
        else:
            longs = list(def_longs) if long_candidates is None else list(long_candidates)
            shorts = list(def_shorts) if short_candidates is None else list(short_candidates)
        if reg == "US" and getattr(cfg, "enable_leveraged_etfs", False) and long_candidates is None:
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

        bench_syms = ("NIFTYBEES.NS", "BANKBEES.NS", "^NSEI") if reg == "IN" else ("SPY", "QQQ", "IWM")
        primary_bench = "NIFTYBEES.NS" if reg == "IN" else "SPY"
        spy_df = ohlcv_daily_map.get(primary_bench, pd.DataFrame())
        if spy_df.empty and reg == "IN":
            spy_df = ohlcv_daily_map.get("^NSEI", pd.DataFrame())
        spy_closes = (
            [float(x) for x in spy_df["Close"].dropna().tolist()][-90:]
            if not spy_df.empty and "Close" in spy_df.columns
            else None
        )
        macro_sigs: Dict[str, Dict[str, Any]] = {}
        for idx_sym in bench_syms:
            idx_df = ohlcv_daily_map.get(idx_sym)
            idx_5m = intraday_map.get(idx_sym) if intraday_map else None
            intraday_chg = 0.0
            if isinstance(idx_df, pd.DataFrame) and len(idx_df) >= 2 and "Close" in idx_df.columns:
                prev_c = float(idx_df["Close"].dropna().iloc[-2])
                curr_c = (
                    float(idx_5m["Close"].dropna().iloc[-1])
                    if isinstance(idx_5m, pd.DataFrame) and not idx_5m.empty and "Close" in idx_5m.columns
                    else float(idx_df["Close"].dropna().iloc[-1])
                )
                if prev_c > 0:
                    intraday_chg = round(((curr_c - prev_c) / prev_c) * 100.0, 2)
            if getattr(cfg, "enable_day_trading_mode", False) and isinstance(idx_5m, pd.DataFrame) and len(idx_5m) >= 15:
                idx_sig = summarize_chart_signal(compute_technical_indicators(idx_5m), idx_sym)
                idx_sig["intraday_change_pct"] = intraday_chg
                macro_sigs[idx_sym] = idx_sig
                with _CACHE_LOCK:
                    _LAST_SIGNAL_CACHE[idx_sym] = idx_sig
            elif isinstance(idx_df, pd.DataFrame) and len(idx_df) >= 20:
                idx_sig = summarize_chart_signal(compute_technical_indicators(idx_df), idx_sym)
                idx_sig["intraday_change_pct"] = intraday_chg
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
                    region=reg,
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
            has_vol_data = bool("Volume" in df.columns and not df["Volume"].dropna().empty)
            avg_vol = float(df["Volume"].dropna().tail(20).mean()) if has_vol_data else 1_000_000.0
            cal = calibrate_mc_params_from_closes(
                closes,
                bias=bias,
                momentum_score=sig["momentum_score"],
                rsi14=sig["rsi14"],
                avg_volume=avg_vol,
                trend=sig["trend"],
            )
            spot_px_mc = sig["last_close"] if (getattr(cfg, "enable_day_trading_mode", False) and sig.get("last_close", 0.0) > 0) else scan_res["spot_price"]
            n_sig = news_signals_map.get(sym) or {}
            cal["atr14"] = float(sig.get("atr14", 0.0) or 0.0)
            cal["gs_beta"] = gs_metrics.get("beta_vs_benchmark")
            cal["volume_data_available"] = has_vol_data
            cal["tca_roundtrip_pct"] = _estimate_tca_roundtrip_pct(
                spot_price=spot_px_mc,
                avg_volume=avg_vol,
                sigma_daily=float(cal.get("sigma_daily", 0.018)),
                side="SELL" if bias == "SHORT" else "BUY",
                market_region=reg,
                symbol=sym,
            )
            cal["news_count"] = int(n_sig.get("news_count", 0) or 0)
            cal["news_sentiment"] = float(n_sig.get("news_sentiment", 0.0) or 0.0)
            cal["news_bias"] = str(n_sig.get("news_bias") or "NEUTRAL_NEWS")
            cal["news_catalysts"] = list(n_sig.get("catalysts") or [])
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
                "volume_data_available": has_vol_data,
                "sigma_daily": float(cal.get("sigma_daily", 0.018)),
                "tca_roundtrip_pct": float(cal.get("tca_roundtrip_pct", 0.0012)),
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
            sigma_d = float(cal.get("sigma_daily", 0.018))
            avg_v = float(cal.get("avg_volume") or 1_000_000.0)
            tca_rt_est = _estimate_tca_roundtrip_pct(
                spot_price=spot,
                avg_volume=avg_v,
                sigma_daily=sigma_d,
                side="SELL" if bias == "SHORT" else "BUY",
            )
            spec = {
                "symbol": sym_u,
                "mu_daily": float(np.clip(mu_adj, -0.008, 0.008)),
                "sigma_daily": sigma_d,
                "skewness": float(cal.get("skewness", 0.0)),
                "bias": bias,
                "tca_roundtrip_pct": tca_rt_est,
            }
            specs.append(spec)
            meta_by_sym[sym_u] = {**cal, "spot_price": round(spot, 2), "bias": bias, "tca_roundtrip_pct": tca_rt_est}

        if not specs:
            return [], 0.0

        eff_h = 5 if getattr(cfg, "enable_day_trading_mode", False) else int(cfg.mc_horizon_days)
        eff_sl = float(getattr(cfg, "intraday_stop_loss_pct", 4.0)) if getattr(cfg, "enable_day_trading_mode", False) else float(cfg.equity_stop_loss_pct)
        eff_tp = float(getattr(cfg, "intraday_take_profit_pct", 10.0)) if getattr(cfg, "enable_day_trading_mode", False) else float(cfg.equity_take_profit_pct)
        mc_map, mc_ms = run_zero_latency_mc_batch(
            specs,
            horizon_days=eff_h,
            n_paths=cfg.mc_paths,
            stop_loss_pct=eff_sl,
            take_profit_pct=eff_tp,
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
                "volume_data_available": bool(c.get("volume_data_available", c.get("avg_volume") is not None)),
                "sigma_daily": float(c.get("sigma_daily", 0.018)),
                "atr14": float(c.get("atr14") or 0.0),
                "gs_beta": c.get("gs_beta"),
                "tca_roundtrip_pct": float(c.get("tca_roundtrip_pct", 0.0012)),
                "news_count": int(c.get("news_count", 0) or 0),
                "news_sentiment": float(c.get("news_sentiment", 0.0) or 0.0),
                "news_bias": str(c.get("news_bias") or "NEUTRAL_NEWS"),
                "news_catalysts": list(c.get("news_catalysts") or []),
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
        macro_snapshot_override: Optional[Dict[str, Any]] = None,
        use_as_of_cutoff: bool = False,
        daily_ohlcv_map: Optional[Dict[str, pd.DataFrame]] = None,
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
            macro_snapshot_override=macro_snapshot_override,
            use_as_of_cutoff=use_as_of_cutoff,
            daily_ohlcv_map=daily_ohlcv_map,
        )
        return (acts[0] if acts else None), pf_state

    def _record_orb_gate_block(
        self,
        *,
        symbol: str,
        side: str,
        price: float,
        signal_source: str,
        gate_result: Dict[str, Any],
        actions_out: List[Dict[str, Any]],
    ) -> None:
        """Persist an ORB pre-trade gate rejection to blocked_trades.jsonl and append cycle action."""
        record_blocked_trade(
            {
                "symbol": symbol,
                "side": side,
                "signal_source": signal_source,
                "rule": gate_result["rule"],
                "rejection_reason": gate_result["rejection_reason"],
                "action": "BLOCKED",
                "metric": gate_result.get("metric"),
                "limit": gate_result.get("limit"),
                "details": gate_result,
            },
            log_path=self.blocked_trades_log_path,
        )
        actions_out.append({
            "action": f"ORB_GATE_BLOCK_{gate_result['rule']}",
            "symbol": symbol,
            "qty": 0,
            "price": price,
            "rule": gate_result["rule"],
            "orb_tca_gate": gate_result,
            "ok": False,
            "msg": gate_result["rejection_reason"],
        })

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
        macro_snapshot_override: Optional[Dict[str, Any]] = None,
        use_as_of_cutoff: bool = False,
        daily_ohlcv_map: Optional[Dict[str, pd.DataFrame]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Execute up to max_entries eligible equity/leveraged-ETF setups using cash or margin buying power."""
        if not (allow_exec and cfg.auto_deploy_cash):
            return [], pf_state

        reg = (getattr(cfg, "market_region", None) or self.market_region or "US").strip().upper()
        eff_tz = IST_TZ if reg == "IN" else ET_TZ
        eff_now_et = (now_et or datetime.datetime.now(eff_tz)).astimezone(eff_tz)
        desk_cfg = self.get_desk_v2_config()
        risk_engine = self.get_risk_budget_engine()
        port_risk_engine = self.get_portfolio_risk_engine(cfg)
        macro_snapshot = self._load_t1_macro_snapshot(
            now_et=eff_now_et,
            use_as_of_cutoff=use_as_of_cutoff,
            macro_snapshot_override=macro_snapshot_override,
        )
        equity_curve = self._update_and_build_equity_curve(pf_state, ap_state, eff_now_et)

        # Hard EOD entry cutoff (15:25 ET US / 15:10 IST India) and intraday circuit-breaker halt block all new entries
        eod_blocked, eod_reason = is_eod_entry_cutoff_active(
            now_et=eff_now_et,
            cutoff_hhmm=desk_cfg.eod_entry_cutoff_et,
            allow_after_hours=eff_after_hours,
            market_region=reg,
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

        portfolio_cb = port_risk_engine.evaluate_drawdown_circuit_breaker(equity_curve)
        if portfolio_cb.get("triggered"):
            cb_msg = f"Portfolio drawdown circuit breaker active: {portfolio_cb.get('reason')}"
            record_blocked_trade(
                {
                    "symbol": "PORTFOLIO",
                    "side": "ENTRY",
                    "signal_source": "Meridian Auto-Pilot",
                    "rule": "PORTFOLIO_DRAWDOWN_CIRCUIT_BREAKER",
                    "rejection_reason": cb_msg,
                    "action": "BLOCKED",
                    "details": portfolio_cb,
                },
                log_path=self.blocked_trades_log_path,
            )
            return [{
                "action": "PORTFOLIO_CIRCUIT_BREAKER_HALT",
                "symbol": "PORTFOLIO",
                "qty": 0,
                "ok": False,
                "msg": cb_msg,
                "drawdown_circuit_breaker": portfolio_cb,
            }], pf_state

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
                min_tca_sl = max(
                    1.5,
                    round(float(pick.get("tca_roundtrip_pct") or 0.0012) * 100.0 * 2.5, 2),
                )
                atr_bands = compute_atr_exit_bands(
                    entry_price=px,
                    atr14=atr14,
                    side=exec_side,
                    min_sl_pct=min_tca_sl,
                    min_rr=max(1.5, float(getattr(cfg, "day_trader_min_rr", 1.5))),
                )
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
            raw_avg_vol = pick.get("avg_volume")
            has_vol_data = bool(pick.get("volume_data_available", raw_avg_vol is not None))
            orb_guard_active = (
                cand_signal_source == "day-trader-skill ORB"
                and getattr(desk_cfg, "enable_orb_friction_guard", True)
            )
            if orb_guard_active:
                liq_floor = check_orb_liquidity_floor(
                    symbol=pick["ticker"],
                    entry_price=px,
                    avg_volume=float(raw_avg_vol) if raw_avg_vol is not None else None,
                    volume_data_available=has_vol_data,
                    min_adv_usd=float(getattr(desk_cfg, "orb_min_adv_usd", 25_000_000.0)),
                )
                if not liq_floor["allowed"]:
                    self._record_orb_gate_block(
                        symbol=pick["ticker"],
                        side=exec_side,
                        price=px,
                        signal_source=cand_signal_source,
                        gate_result=liq_floor,
                        actions_out=actions_out,
                    )
                    continue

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
                market_region=reg,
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
                        enforce_entry_window=(False if reg == "IN" else not bool(eff_after_hours)),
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

            asset_vols, cand_vol, corr_mat = self._collect_asset_vols_and_corr(
                pf_state.get("positions", []),
                ap_state,
                candidate_op=pick,
                daily_ohlcv_map=daily_ohlcv_map,
            )
            port_gate = port_risk_engine.evaluate_pre_trade_gate(
                symbol=pick["ticker"],
                side=exec_side,
                proposed_notional_usd=qty * px,
                entry_price=px,
                positions=pf_state.get("positions", []),
                equity_usd=total_eq,
                asset_vols=asset_vols,
                candidate_ann_vol=cand_vol,
                corr_matrix=corr_mat,
                macro_snapshot=macro_snapshot,
                equity_curve=equity_curve,
                min_order_usd=eff_min_order,
                allow_scale_down=True,
            )
            if not port_gate["allowed"]:
                record_blocked_trade(
                    {
                        "symbol": pick["ticker"],
                        "side": exec_side,
                        "signal_source": cand_signal_source,
                        "rule": port_gate["rule"],
                        "rejection_reason": port_gate["rejection_reason"],
                        "action": "BLOCKED",
                        "details": {
                            "macro_throttle": port_gate.get("macro_throttle"),
                            "projected_gross_exposure": port_gate.get("projected_gross_exposure"),
                            "projected_net_exposure": port_gate.get("projected_net_exposure"),
                            "projected_portfolio_vol": port_gate.get("projected_portfolio_vol"),
                            "target_ann_vol": port_gate.get("target_ann_vol"),
                        },
                    },
                    log_path=self.blocked_trades_log_path,
                )
                actions_out.append({
                    "action": f"PORTFOLIO_RISK_BLOCK_{port_gate['rule']}",
                    "symbol": pick["ticker"],
                    "qty": 0,
                    "price": px,
                    "rule": port_gate["rule"],
                    "portfolio_risk": port_gate,
                    "ok": False,
                    "msg": port_gate["rejection_reason"],
                })
                continue
            if port_gate.get("scaled") and int(port_gate.get("approved_shares") or 0) < qty:
                qty = int(port_gate["approved_shares"])
                if qty < 1:
                    continue
                record_blocked_trade(
                    {
                        "symbol": pick["ticker"],
                        "side": exec_side,
                        "signal_source": cand_signal_source,
                        "rule": port_gate["rule"],
                        "rejection_reason": (
                            f"Scaled {pick['ticker']} to {qty} sh (${qty * px:,.2f}) by PortfolioRiskEngine "
                            f"({', '.join(port_gate.get('scale_reasons') or [])})."
                        ),
                        "action": "SCALED_DOWN",
                        "details": {
                            "approved_shares": qty,
                            "macro_throttle": port_gate.get("macro_throttle"),
                            "projected_gross_exposure": port_gate.get("projected_gross_exposure"),
                            "projected_net_exposure": port_gate.get("projected_net_exposure"),
                            "projected_portfolio_vol": port_gate.get("projected_portfolio_vol"),
                        },
                    },
                    log_path=self.blocked_trades_log_path,
                )

            port_risk_summary = {
                "rule": port_gate.get("rule"),
                "scaled": bool(port_gate.get("scaled")),
                "scale_reasons": list(port_gate.get("scale_reasons") or []),
                "macro_throttle": port_gate.get("macro_throttle"),
                "macro_as_of": port_gate.get("macro_as_of"),
                "projected_gross_exposure": port_gate.get("projected_gross_exposure"),
                "effective_gross_cap": port_gate.get("effective_gross_cap"),
                "projected_net_exposure": port_gate.get("projected_net_exposure"),
                "effective_net_cap": port_gate.get("effective_net_cap"),
                "projected_portfolio_vol": port_gate.get("projected_portfolio_vol"),
                "target_ann_vol": port_gate.get("target_ann_vol"),
            }

            orb_gate: Optional[Dict[str, Any]] = None
            if orb_guard_active:
                sigma_daily = float(pick.get("sigma_daily") or 0.0)
                if sigma_daily > 0.0:
                    eff_vol_pct = sigma_daily * 100.0
                elif float(pick.get("gs_vol_pct") or 0.0) > 0.0:
                    eff_vol_pct = float(pick["gs_vol_pct"]) / math.sqrt(252.0)
                elif atr14 > 0.0 and px > 0.0:
                    eff_vol_pct = (atr14 / px) * 100.0
                else:
                    eff_vol_pct = 1.80
                orb_gate = evaluate_orb_tca_liquidity_gate(
                    symbol=pick["ticker"],
                    side=exec_side,
                    quantity=qty,
                    entry_price=px,
                    stop_loss_price=sl_px,
                    take_profit_price=tp_px,
                    avg_volume=float(raw_avg_vol) if raw_avg_vol is not None else None,
                    volume_data_available=has_vol_data,
                    daily_volatility_pct=eff_vol_pct,
                    desk_config=desk_cfg,
                )
                if not orb_gate["allowed"]:
                    self._record_orb_gate_block(
                        symbol=pick["ticker"],
                        side=exec_side,
                        price=px,
                        signal_source=cand_signal_source,
                        gate_result=orb_gate,
                        actions_out=actions_out,
                    )
                    continue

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
            curr_sym_lbl = "₹" if reg == "IN" else "$"
            if reg == "US":
                pf_ok, pf_err = validate_order_preflight(
                    symbol=pick["ticker"],
                    side=exec_side,
                    quantity=qty,
                    spot_price=px,
                    stop_loss_price=sl_px,
                    take_profit_price=tp_px,
                )
                if not pf_ok:
                    actions_out.append({
                        "action": "PREFLIGHT_REJECTED",
                        "symbol": pick["ticker"],
                        "asset_class": "Equities",
                        "strategy_type": strat_label,
                        "qty": qty,
                        "price": px,
                        "ok": False,
                        "msg": f"Pre-flight order check rejected {pick['ticker']}: {pf_err}",
                    })
                    continue

            if getattr(cfg, "dry_run_mode", False):
                actions_out.append({
                    "action": "DRY_RUN_PREVIEW",
                    "symbol": pick["ticker"],
                    "asset_class": "Equities",
                    "strategy_type": strat_label,
                    "side": exec_side,
                    "qty": qty,
                    "price": px,
                    "stop_loss_price": sl_px,
                    "take_profit_price": tp_px,
                    "dry_run": True,
                    "ok": True,
                    "msg": f"DRY_RUN preview: {exec_side} {qty} {pick['ticker']} @ {curr_sym_lbl}{px:,.2f} (SL {curr_sym_lbl}{sl_px:,.2f} / TP {curr_sym_lbl}{tp_px:,.2f})",
                })
                continue
            ok, msg, trade_rec = self.engine.execute_trade(
                symbol=pick["ticker"],
                asset_class="Equities",
                side=exec_side,
                quantity=qty,
                price=px,
                strategy_type=strat_label,
                signal_source=cand_signal_source,
                horizon=cand_horizon,
                routing_venue=("NSE" if reg == "IN" else "SMART"),
                stop_loss_price=sl_px,
                take_profit_price=tp_px,
                average_daily_volume=float(pick.get("avg_volume") or 1_000_000.0),
                queue_if_closed=not bool(eff_after_hours),
                current_time=eff_now_et,
                thesis=thesis_str,
                invalidation_condition=f"Stop-loss -{eff_sl_pct:.1f}% ({curr_sym_lbl}{sl_px:,.2f}) or trailing lock -{eff_dd_pct:.1f}%.",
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
                "portfolio_risk": port_risk_summary,
                "orb_tca_gate": orb_gate,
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
                    reg == "US"
                    and should_mirror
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
                elif reg == "IN" and quotes_override is None and getattr(cfg, "mirror_to_kite_dry_run", True):
                    try:
                        from tools.kite_client import KiteClient
                        kc = KiteClient()
                        if kc.is_installed:
                            act_rec["kite_dry_run"] = kc.preview_order(
                                symbol=pick["ticker"],
                                side=exec_side,
                                quantity=int(qty),
                                order_type="MARKET",
                                product=("MIS" if is_day_trade else "CNC"),
                            )
                    except Exception:
                        pass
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
        now_et: Optional[datetime.datetime] = None,
        use_as_of_cutoff: bool = False,
        macro_snapshot_override: Optional[Dict[str, Any]] = None,
        ap_state: Optional[Dict[str, Any]] = None,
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

        eff_now_et = (now_et or datetime.datetime.now(ZoneInfo("America/New_York"))).astimezone(ZoneInfo("America/New_York"))
        port_risk_engine = self.get_portfolio_risk_engine(cfg)
        macro_snapshot = self._load_t1_macro_snapshot(
            now_et=eff_now_et,
            use_as_of_cutoff=use_as_of_cutoff,
            macro_snapshot_override=macro_snapshot_override,
        )
        equity_curve = self._update_and_build_equity_curve(pf_state, ap_state, eff_now_et)
        portfolio_cb = port_risk_engine.evaluate_drawdown_circuit_breaker(equity_curve)
        if portfolio_cb.get("triggered"):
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
                        opt_vols, opt_cand_vol, _ = self._collect_asset_vols_and_corr(
                            pf_state.get("positions", []),
                            ap_state,
                            candidate_op=op,
                        )
                        opt_gate = port_risk_engine.evaluate_pre_trade_gate(
                            symbol=sym,
                            side="BUY",
                            proposed_notional_usd=contracts_qty * mid_px * 100.0,
                            entry_price=mid_px * 100.0,
                            positions=pf_state.get("positions", []),
                            equity_usd=total_eq,
                            asset_vols=opt_vols,
                            candidate_ann_vol=opt_cand_vol,
                            macro_snapshot=macro_snapshot,
                            equity_curve=equity_curve,
                            allow_scale_down=True,
                        )
                        if not opt_gate["allowed"]:
                            actions_out.append({
                                "action": f"PORTFOLIO_RISK_BLOCK_{opt_gate['rule']}",
                                "symbol": sym,
                                "asset_class": "Options",
                                "qty": 0,
                                "rule": opt_gate["rule"],
                                "ok": False,
                                "msg": opt_gate["rejection_reason"],
                            })
                            continue
                        if opt_gate.get("scaled") and int(opt_gate.get("approved_shares") or 0) < contracts_qty:
                            contracts_qty = int(opt_gate["approved_shares"])
                            if contracts_qty < 1:
                                continue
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
                            fut_vols, fut_cand_vol, _ = self._collect_asset_vols_and_corr(
                                pf_state.get("positions", []),
                                ap_state,
                                candidate_op=fut_op,
                            )
                            fut_gate = port_risk_engine.evaluate_pre_trade_gate(
                                symbol=sym,
                                side=side,
                                proposed_notional_usd=n_contracts * last_px * mult,
                                entry_price=last_px * mult,
                                positions=pf_state.get("positions", []),
                                equity_usd=total_eq,
                                asset_vols=fut_vols,
                                candidate_ann_vol=fut_cand_vol,
                                macro_snapshot=macro_snapshot,
                                equity_curve=equity_curve,
                                allow_scale_down=True,
                            )
                            if not fut_gate["allowed"]:
                                actions_out.append({
                                    "action": f"PORTFOLIO_RISK_BLOCK_{fut_gate['rule']}",
                                    "symbol": sym,
                                    "asset_class": "Futures",
                                    "qty": 0,
                                    "rule": fut_gate["rule"],
                                    "ok": False,
                                    "msg": fut_gate["rejection_reason"],
                                })
                                n_contracts = 0
                            elif fut_gate.get("scaled") and int(fut_gate.get("approved_shares") or 0) < n_contracts:
                                n_contracts = int(fut_gate["approved_shares"])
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
        collision-free per-leg `run_id`, Kite-style pre-flight validation, dry-run preview support,
        ambiguous-outcome reconciliation (preventing duplicate orders), and returned broker metadata.
        """
        if _is_india_market_symbol(symbol):
            msg = f"Skipped Alpaca mirror for Indian/Kite symbol {symbol}; isolated from US AutoPortfolioManager."
            return False, msg, {"broker_sync_status": "SKIPPED_NON_US_SYMBOL", "broker_sync_error": msg}
        pf_ok, pf_err = validate_order_preflight(
            symbol=symbol,
            side=side,
            quantity=quantity if quantity is not None else 1,
            spot_price=spot_price,
            stop_loss_price=stop_loss_price if float(stop_loss_price or 0.0) > 0 else None,
            take_profit_price=take_profit_price if float(take_profit_price or 0.0) > 0 else None,
        )
        if not pf_ok:
            return False, f"Pre-flight validation failed: {pf_err}", {
                "broker_sync_status": "PREFLIGHT_REJECTED",
                "broker_sync_error": pf_err,
            }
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
        if getattr(cfg, "dry_run_mode", False):
            preview = {
                "broker": "Alpaca Paper",
                "symbol": sym,
                "side": str(side or "BUY").upper(),
                "quantity": int(quantity) if quantity is not None else None,
                "spot_price": float(spot_price),
                "stop_loss_price": float(stop_loss_price or 0.0),
                "take_profit_price": float(take_profit_price or 0.0),
                "order_class": "bracket" if cfg.use_alpaca_bracket_orders else "simple",
                "run_id": base_run_id,
                "dry_run": True,
            }
            return True, f"DRY_RUN preview for {sym} (no order sent to Alpaca).", {
                "broker_sync_status": "DRY_RUN",
                "dry_run": True,
                "order_preview": preview,
            }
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
            eff_funds = acct_bp if float(getattr(cfg, "max_leverage_ratio", 1.0) or 1.0) > 1.0 else min(acct_cash, acct_bp)
            if quantity is not None and int(quantity) > 0:
                if acct_eq <= 0 or eff_funds < spot_price:
                    msg = f"Insufficient Alpaca Paper funds (${eff_funds:,.2f}) for {sym}."
                    return False, msg, {"broker_sync_status": "FAILED", "broker_sync_error": msg}
                ap_qty = int(quantity)
                # Scale down proportionally if local NAV order notional exceeds Alpaca Paper buying power or single-name budget
                max_ap_budget = min(eff_funds * 0.85, max(acct_eq * float(cfg.max_deploy_equity_pct), spot_price))
                if (ap_qty * spot_price) > (eff_funds * 0.85) or (ap_qty * spot_price) > (acct_eq * max(0.15, float(cfg.max_deploy_equity_pct) * 1.5)):
                    ap_qty = max(1, int(max_ap_budget // spot_price))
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
                # Kite-CLI ambiguous-write rule: on timeout/connection/5xx, inspect broker state BEFORE retrying/falling back
                if _is_ambiguous_broker_error(bracket_msg):
                    try:
                        post_held = {norm_fn(p.get("symbol") or "") for p in ap.get_positions()}
                        post_open = [o for o in ap.get_orders(status="open") if norm_fn(o.get("symbol") or "") == sym]
                        if sym in post_held or post_open:
                            found_id = str((post_open[0].get("id") if post_open else "") or "")
                            found_cid = str((post_open[0].get("client_order_id") if post_open else "") or "")
                            return True, f"Reconciled ambiguous bracket outcome for {sym}; order already live on Alpaca.", {
                                "alpaca_order_id": found_id,
                                "alpaca_client_order_id": found_cid,
                                "broker_sync_status": "SYNCED",
                                "reconciled_from_ambiguous": True,
                            }
                    except Exception as recon_exc:
                        err = (
                            f"Ambiguous bracket error ({bracket_msg}) and reconciliation check failed ({recon_exc}); "
                            "halted fallback to prevent duplicate order."
                        )
                        return False, err, {
                            "broker_sync_status": "OUTCOME_UNKNOWN",
                            "outcome": "unknown",
                            "broker_sync_error": err,
                        }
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
        long_candidates: Optional[List[str]] = None,
        short_candidates: Optional[List[str]] = None,
        macro_snapshot_override: Optional[Dict[str, Any]] = None,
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

            reg = (getattr(cfg, "market_region", None) or self.market_region or "US").strip().upper()
            eff_tz = IST_TZ if reg == "IN" else ET_TZ
            now_et = (now_et_override or datetime.datetime.now(eff_tz)).astimezone(eff_tz)
            today_key = now_et.date().isoformat()
            if (ap_state.get("daily_circuit_breakers") or {}).get("date") != today_key:
                pre_mtm_state = self.engine.load_portfolio()
                pre_start_eq = float(pre_mtm_state.get("total_equity") or pre_mtm_state.get("initial_cash") or 100_000.0)
                ap_state["daily_circuit_breakers"] = {
                    "date": today_key,
                    "start_equity": pre_start_eq,
                    "tripped": False,
                    "triggers": [],
                    "alert_dispatched": False,
                }
            market_open = is_market_open(reg, now_et)
            eff_after_hours = bool(force_after_hours if force_after_hours is not None else cfg.allow_after_hours_paper)
            allow_exec = execute_trades and (market_open or eff_after_hours)

            t0 = time.perf_counter()
            pf_state = self.engine.mark_to_market(quotes=quotes_override, current_time=now_et)
            actions: List[Dict[str, Any]] = []
            cycle_exit_timestamps: Dict[str, str] = {}
            for lc_ev in pf_state.get("last_lifecycle_events", []):
                if lc_ev.get("event") == "BRACKET_EXIT":
                    sym_b = str(lc_ev.get("symbol") or "").upper()
                    if sym_b:
                        cycle_exit_timestamps[sym_b] = now_et.isoformat()
                    act_bracket: Dict[str, Any] = {
                        "action": "CLOSE",
                        "trigger_type": "BRACKET_EXIT",
                        "position_id": lc_ev.get("position_id"),
                        "symbol": lc_ev.get("symbol"),
                        "ok": True,
                        "reason": lc_ev.get("detail", "BRACKET_EXIT"),
                    }
                    if reg == "US" and quotes_override is None and cfg.mirror_to_alpaca and self._is_live_portfolio_engine() and lc_ev.get("symbol"):
                        ap_ok, ap_msg = self._mirror_close_to_alpaca(lc_ev["symbol"])
                        act_bracket["alpaca_mirror"] = {"ok": ap_ok, "msg": ap_msg}
                    actions.append(act_bracket)

            chart_analysis = self.analyze_invested_charts(
                portfolio_state=pf_state,
                cfg=cfg,
                ohlcv_map=intraday_ohlcv_override,
            )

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
                            if reg == "US" and ok and ev.get("asset_class") in ("Equities", "Options") and quotes_override is None and cfg.mirror_to_alpaca and self._is_live_portfolio_engine():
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
                if any(a.get("action") == "CLOSE" and a.get("trigger_type") != "BRACKET_EXIT" and a.get("ok") for a in actions):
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
                market_region=reg,
            )

            open_eq_syms = {
                str(p.get("symbol") or "").upper()
                for p in pf_state.get("positions", [])
                if p.get("asset_class") == "Equities"
            }

            opportunities = self.scan_opportunities(
                long_candidates=long_candidates,
                short_candidates=short_candidates,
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
                if allow_exec and opportunities:
                    if quotes_override is None:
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
                    else:
                        for op in opportunities:
                            t_sym = str(op.get("ticker") or "").upper()
                            if float(quotes_override.get(t_sym) or 0.0) > 0:
                                op["spot_price"] = float(quotes_override[t_sym])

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
                        macro_snapshot_override=macro_snapshot_override,
                        use_as_of_cutoff=(now_et_override is not None),
                        daily_ohlcv_map=daily_ohlcv_override,
                    )
                    if deploy_acts:
                        actions.extend(deploy_acts)
                except Exception as exc:
                    actions.append(self._exclude_issue(
                        alert_type="AUTO_DEPLOY_EXCLUDED",
                        step_name="slow-scan MC auto-deploy",
                        exc=exc,
                    ))

                portfolio_cb_pre = self.get_portfolio_risk_engine(cfg).evaluate_drawdown_circuit_breaker(
                    self._update_and_build_equity_curve(pf_state, ap_state, now_et)
                )
                if reg == "US" and not cb_state.get("tripped") and not portfolio_cb_pre.get("triggered") and not eod_blocked:
                    try:
                        deriv_acts, pf_state = self._deploy_derivatives_setups(
                            pf_state=pf_state,
                            opportunities=opportunities,
                            cfg=cfg,
                            allow_exec=allow_exec,
                            eff_after_hours=eff_after_hours,
                            quotes_override=quotes_override,
                            now_et=now_et,
                            use_as_of_cutoff=(now_et_override is not None),
                            macro_snapshot_override=macro_snapshot_override,
                            ap_state=ap_state,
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

            portfolio_risk_telemetry = self.build_portfolio_risk_telemetry(
                pf_state,
                ap_state=ap_state,
                cfg=cfg,
                now_et=now_et,
                use_as_of_cutoff=(now_et_override is not None),
                macro_snapshot_override=macro_snapshot_override,
            )
            portfolio_cb_tripped = bool((portfolio_risk_telemetry.get("drawdown_circuit_breaker") or {}).get("triggered"))
            cb_triggers = list(cb_state.get("triggers") or [])
            if portfolio_cb_tripped:
                cb_reason = str((portfolio_risk_telemetry.get("drawdown_circuit_breaker") or {}).get("reason") or "")
                if cb_reason and cb_reason not in cb_triggers:
                    cb_triggers.append(cb_reason)

            mc_compute_ms = max([float(op.get("mc_compute_ms") or 0.0) for op in opportunities] or [0.0])
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            summary = {
                "market_region": reg,
                "currency": pf_state.get("currency", "INR" if reg == "IN" else "USD"),
                "currency_symbol": pf_state.get("currency_symbol", "₹" if reg == "IN" else "$"),
                "timestamp_et": now_et.isoformat(),
                "market_open": market_open,
                "execution_enabled": allow_exec,
                "circuit_breaker_tripped": bool(cb_state.get("tripped")) or portfolio_cb_tripped,
                "circuit_breaker_triggers": cb_triggers,
                "portfolio_risk_telemetry": portfolio_risk_telemetry,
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
                hist_cur = dict(latest_state.get("daily_equity_history") or {})
                for d_k, eq_v in (ap_state.get("daily_equity_history") or {}).items():
                    hist_cur[d_k] = eq_v
                if len(hist_cur) > 252:
                    for old_k in sorted(hist_cur.keys())[:-252]:
                        hist_cur.pop(old_k, None)
                latest_state["daily_equity_history"] = hist_cur
                latest_state["peak_equity"] = round(
                    max(float(latest_state.get("peak_equity") or 0.0), float(ap_state.get("peak_equity") or 0.0)),
                    2,
                )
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

        # 1b. Kite CLI LTP for Indian NSE/BSE symbols when authenticated
        try:
            from tools.kite_client import KiteClient, is_indian_symbol
            in_missing = [s for s in clean if s not in out and is_indian_symbol(s)]
            if in_missing:
                kc = KiteClient()
                if kc.is_authenticated():
                    out.update(kc.get_ltp(in_missing))
        except Exception:
            pass

        # 2. Alpaca Data v2 REST snapshots (~250ms batch) for remaining US equity symbols
        missing = [s for s in clean if s not in out]
        us_missing = [s for s in missing if "=" not in s and "." not in s and not s.startswith("^")]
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
        long_candidates: Optional[List[str]] = None,
        short_candidates: Optional[List[str]] = None,
        macro_snapshot_override: Optional[Dict[str, Any]] = None,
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
        reg = (getattr(cfg, "market_region", None) or self.market_region or "US").strip().upper()
        eff_tz = IST_TZ if reg == "IN" else ET_TZ
        desk_cfg = self.get_desk_v2_config()
        self._sync_engine_leverage(cfg)
        now_et = (now_et_override or datetime.datetime.now(eff_tz)).astimezone(eff_tz)
        market_open = is_market_open(reg, now_et)
        eff_after_hours = bool(force_after_hours if force_after_hours is not None else cfg.allow_after_hours_paper)
        allow_exec = execute_trades and (market_open or eff_after_hours)
        today_key = now_et.date().isoformat()

        pre_state = self.engine.load_portfolio()
        positions = list(pre_state.get("positions", []))
        ap_state = migrate_auto_pilot_state(
            load_auto_pilot_state(self.state_path),
            open_positions=positions,
        )
        if (ap_state.get("daily_circuit_breakers") or {}).get("date") != today_key:
            pre_start_eq = float(pre_state.get("total_equity") or pre_state.get("initial_cash") or 100_000.0)
            ap_state["daily_circuit_breakers"] = {
                "date": today_key,
                "start_equity": pre_start_eq,
                "tripped": False,
                "triggers": [],
                "alert_dispatched": False,
            }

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
        for lc_ev in pf_state.get("last_lifecycle_events", []):
            if lc_ev.get("event") == "BRACKET_EXIT":
                sym_b = str(lc_ev.get("symbol") or "").upper()
                if sym_b:
                    fast_exit_timestamps[sym_b] = now_et.isoformat()
                    ap_state.setdefault("symbol_exit_timestamps", {})[sym_b] = now_et.isoformat()
                act_bracket: Dict[str, Any] = {
                    "action": "CLOSE",
                    "trigger_type": "BRACKET_EXIT",
                    "position_id": lc_ev.get("position_id"),
                    "symbol": lc_ev.get("symbol"),
                    "ok": True,
                    "reason": lc_ev.get("detail", "BRACKET_EXIT"),
                }
                if reg == "US" and quotes_override is None and cfg.mirror_to_alpaca and self._is_live_portfolio_engine() and lc_ev.get("symbol"):
                    ap_ok, ap_msg = self._mirror_close_to_alpaca(lc_ev["symbol"])
                    act_bracket["alpaca_mirror"] = {"ok": ap_ok, "msg": ap_msg}
                actions.append(act_bracket)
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
                        if reg == "US" and ok and ev.get("asset_class") in ("Equities", "Options") and quotes_override is None and cfg.mirror_to_alpaca and self._is_live_portfolio_engine():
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
            if any(a.get("action") == "CLOSE" and a.get("trigger_type") != "BRACKET_EXIT" and a.get("ok") for a in actions):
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
                    pf_state = self.engine.load_portfolio()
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
                        macro_signals=(macro_signals_override if macro_signals_override is not None else self._last_macro_signals),
                        allow_alpaca_mirror=(quotes_override is None),
                        macro_snapshot_override=macro_snapshot_override,
                        use_as_of_cutoff=(now_et_override is not None),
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
            hist_cur = dict(latest_state.get("daily_equity_history") or {})
            for d_k, eq_v in (ap_state.get("daily_equity_history") or {}).items():
                hist_cur[d_k] = eq_v
            if len(hist_cur) > 252:
                for old_k in sorted(hist_cur.keys())[:-252]:
                    hist_cur.pop(old_k, None)
            latest_state["daily_equity_history"] = hist_cur
            latest_state["peak_equity"] = round(
                max(float(latest_state.get("peak_equity") or 0.0), float(ap_state.get("peak_equity") or 0.0)),
                2,
            )

        portfolio_risk_telemetry = self.build_portfolio_risk_telemetry(
            pf_state,
            ap_state=ap_state,
            cfg=cfg,
            now_et=now_et,
            use_as_of_cutoff=(now_et_override is not None),
            macro_snapshot_override=macro_snapshot_override,
        )
        portfolio_cb_tripped = bool((portfolio_risk_telemetry.get("drawdown_circuit_breaker") or {}).get("triggered"))

        self._mutate_state_atomic(
            _merge_fast_state,
            open_positions=pf_state.get("positions", []),
            save_if_changed_only=True,
        )

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        result = {
            "mode": "FAST_TICK",
            "market_region": reg,
            "currency": pf_state.get("currency", "INR" if reg == "IN" else "USD"),
            "currency_symbol": pf_state.get("currency_symbol", "₹" if reg == "IN" else "$"),
            "timestamp_et": now_et.isoformat(),
            "market_open": market_open,
            "execution_enabled": allow_exec,
            "circuit_breaker_tripped": bool(cb_state.get("tripped")) or portfolio_cb_tripped,
            "portfolio_risk_telemetry": portfolio_risk_telemetry,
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
