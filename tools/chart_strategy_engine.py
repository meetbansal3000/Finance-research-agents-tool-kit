"""
tools/chart_strategy_engine.py - Regime-Adaptive Strategy Engine & Paper Risk Guardrails.

Maps `ChartAnalysisResult` regimes to vetted US Equities & ETFs strategies:
  - TRENDING_UP / TRENDING_DOWN -> EMA Pullback Continuation
  - HIGH_VOL_EXPANSION / Squeeze -> S/R Volatility Breakout
  - RANGING -> VWAP / S&R Mean Reversion

Enforces non-negotiable paper-only safety & institutional risk guardrails:
  - Max 1% paper equity risk per trade (sized from |entry_price - stop_loss|)
  - Max 2% daily drawdown -> trips TRADING_KILL_SWITCH & writes alerts/KILL_SWITCH
  - Max 5 concurrent open positions
  - Mandatory bracket order (hard Stop-Loss + Take-Profit required)
  - Minimum Risk-Reward ratio >= 1.5
  - Blocks execution on STALE_DATA from check_bar_freshness()
  - Blocks execution if get_storage(strict_cloud=True) fails
  - Routes all orders through JournalGate, deterministic client_order_id,
    HMAC ProvenanceLedger signing, and PaperTradingEngine (TRADING_MODE=paper).
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import os
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, Union

import pandas as pd
from pydantic import BaseModel, Field

from data.storage import StorageBackend, StorageUnavailableError, get_storage
from tools.broker_client import (
    generate_client_order_id,
    is_kill_switch_active,
    validate_trading_mode_guard,
)
from tools.chart_engine import ChartAnalysisResult, analyze_ticker_chart
from tools.journal_gate import JournalGate
from tools.ledger import ProvenanceLedger
from tools.llm_router import enforce_paper_safety_env
from tools.market_data_feed import (
    check_bar_freshness,
    get_effective_ticker_timeframe,
    load_chart_desk_config,
)
from tools.paper_trading import PaperTradingEngine

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ALERTS_KILL_SWITCH_PATH = PROJECT_ROOT / "alerts" / "KILL_SWITCH"

MAX_RISK_PER_TRADE_PCT = 0.01       # 1% max paper equity risk per trade
MAX_DAILY_DRAWDOWN_PCT = 0.02       # 2% max daily drawdown -> trips kill switch
MAX_CONCURRENT_POSITIONS = 5        # Max 5 open positions
MIN_RISK_REWARD_RATIO = 1.5         # Minimum R:R >= 1.5
MAX_NOTIONAL_EQUITY_PCT = 0.20      # Compatible with JournalGate 20% cap

STRATEGY_NAMES: Dict[str, str] = {
    "ema_pullback_continuation": "EMA Pullback Continuation",
    "sr_volatility_breakout": "S/R Volatility Breakout",
    "vwap_sr_mean_reversion": "VWAP / S&R Mean Reversion",
}

DEFAULT_STRATEGY_LEDGER = ProvenanceLedger(run_id="chart_strategy_engine")


class TradeSetup(BaseModel):
    symbol: str
    timeframe: str
    strategy_id: str
    side: Literal["BUY", "SELL"]
    entry_price: float = Field(gt=0.0)
    stop_loss: float = Field(gt=0.0)
    take_profit: float = Field(gt=0.0)
    risk_reward_ratio: float = Field(gt=0.0)
    position_size_shares: int = Field(ge=0)
    confidence: float = Field(ge=0.0, le=100.0)
    rationale: str


def select_strategy_for_analysis(analysis: ChartAnalysisResult) -> str:
    """Map market regime & squeeze state to one of the three vetted strategies."""
    pattern_names = {p.name.lower() for p in analysis.patterns}
    has_squeeze = bool(analysis.technicals.squeeze_on) or ("volatility_squeeze" in pattern_names)

    if analysis.regime == "HIGH_VOL_EXPANSION" or has_squeeze:
        return "sr_volatility_breakout"
    if analysis.regime in ("TRENDING_UP", "TRENDING_DOWN"):
        return "ema_pullback_continuation"
    return "vwap_sr_mean_reversion"


def trip_kill_switch(
    reason: str,
    sentinel_path: Path = ALERTS_KILL_SWITCH_PATH,
    set_env: bool = True,
) -> Path:
    """
    Trip the global trading kill switch:
      1. Set TRADING_KILL_SWITCH=1 in process environment (when set_env=True).
      2. Write alerts/KILL_SWITCH sentinel file on disk.
    """
    if set_env:
        os.environ["TRADING_KILL_SWITCH"] = "1"
    path = Path(sentinel_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now(dt.timezone.utc).isoformat()
    path.write_text(f"TRIPPED_AT={ts}\nREASON={reason}\n", encoding="utf-8")
    logger.critical("TRADING_KILL_SWITCH tripped: %s (sentinel=%s)", reason, path)
    return path


def compute_risk_reward_ratio(
    side: str,
    entry_price: float,
    stop_loss: float,
    take_profit: float,
) -> Tuple[bool, float, str]:
    """Validate bracket geometry (mandatory SL + TP) and compute R:R ratio."""
    clean_side = str(side or "").strip().upper()
    if entry_price <= 0 or stop_loss <= 0 or take_profit <= 0:
        return False, 0.0, "MISSING_OR_INVALID_BRACKET: entry, stop_loss, and take_profit must be > 0."

    if clean_side == "BUY":
        if not (stop_loss < entry_price < take_profit):
            return (
                False,
                0.0,
                f"INVALID_BUY_BRACKET: expected stop_loss ({stop_loss}) < entry ({entry_price}) < take_profit ({take_profit}).",
            )
    elif clean_side == "SELL":
        if not (take_profit < entry_price < stop_loss):
            return (
                False,
                0.0,
                f"INVALID_SELL_BRACKET: expected take_profit ({take_profit}) < entry ({entry_price}) < stop_loss ({stop_loss}).",
            )
    else:
        return False, 0.0, f"INVALID_SIDE: {side!r}"

    risk = abs(entry_price - stop_loss)
    reward = abs(take_profit - entry_price)
    if risk <= 1e-9:
        return False, 0.0, "ZERO_STOP_DISTANCE: |entry_price - stop_loss| must be > 0."

    rr = round(reward / risk, 4)
    if rr < MIN_RISK_REWARD_RATIO:
        return (
            False,
            rr,
            f"RISK_REWARD_BELOW_MINIMUM: R:R {rr:.2f} < {MIN_RISK_REWARD_RATIO:.2f}.",
        )
    return True, rr, "OK"


def calculate_position_size_shares(
    paper_equity: float,
    entry_price: float,
    stop_loss: float,
    max_risk_pct: float = MAX_RISK_PER_TRADE_PCT,
    max_notional_pct: float = MAX_NOTIONAL_EQUITY_PCT,
) -> int:
    """
    Size integer shares so max loss at stop_loss <= max_risk_pct (1%) of paper_equity,
    while also respecting max_notional_pct (20%) for JournalGate compatibility.
    """
    if paper_equity <= 0 or entry_price <= 0:
        return 0
    risk_per_share = abs(entry_price - stop_loss)
    if risk_per_share <= 1e-9:
        return 0

    risk_budget = float(paper_equity) * float(max_risk_pct)
    shares_by_risk = int(math.floor(risk_budget / risk_per_share))
    max_notional_shares = int(math.floor((float(paper_equity) * float(max_notional_pct)) / entry_price))
    return max(0, min(shares_by_risk, max_notional_shares))


def build_trade_setup(
    analysis: ChartAnalysisResult,
    paper_equity: float,
    min_rr: float = MIN_RISK_REWARD_RATIO,
) -> Tuple[Optional[TradeSetup], str]:
    """
    Construct and validate a regime-adaptive `TradeSetup` from `ChartAnalysisResult`.
    Returns `(setup, reason)` where `setup` is None if rejected.
    """
    strategy_id = select_strategy_for_analysis(analysis)
    tech = analysis.technicals
    entry = round(float(tech.close), 4)
    atr = max(float(tech.atr_14), entry * 0.002, 0.01)

    if strategy_id == "ema_pullback_continuation":
        if analysis.regime == "TRENDING_DOWN" or (
            analysis.regime != "TRENDING_UP" and analysis.merged_bias == "bearish"
        ):
            side: Literal["BUY", "SELL"] = "SELL"
        else:
            side = "BUY"
    elif strategy_id == "sr_volatility_breakout":
        if analysis.merged_bias == "bearish" or (
            analysis.forecast.directional_probability_down > analysis.forecast.directional_probability_up
        ):
            side = "SELL"
        else:
            side = "BUY"
    else:
        # vwap_sr_mean_reversion
        if entry <= tech.vwap or analysis.merged_bias == "bullish":
            side = "BUY"
        else:
            side = "SELL"

    if side == "BUY":
        sup_candidates = [
            z.low for z in analysis.support_zones if 0 < z.low < entry
        ]
        if analysis.invalidation_level and 0 < analysis.invalidation_level < entry:
            sup_candidates.append(float(analysis.invalidation_level))
        raw_sl = max(sup_candidates) if sup_candidates else (entry - 1.5 * atr)
        # Clamp stop distance between 0.5*ATR and 2.5*ATR
        sl_dist = min(max(entry - raw_sl, 0.5 * atr), 2.5 * atr)
        stop_loss = round(entry - sl_dist, 4)

        res_candidates = [z.mid for z in analysis.resistance_zones if z.mid > entry]
        if analysis.forecast.horizons:
            p75 = float(analysis.forecast.horizons[-1].p75)
            if p75 > entry:
                res_candidates.append(p75)
        min_tp = entry + max(min_rr * sl_dist, 2.0 * atr)
        raw_tp = max([min_tp] + res_candidates) if res_candidates else min_tp
        take_profit = round(max(raw_tp, min_tp), 4)
    else:
        res_candidates = [
            z.high for z in analysis.resistance_zones if z.high > entry
        ]
        if analysis.invalidation_level and analysis.invalidation_level > entry:
            res_candidates.append(float(analysis.invalidation_level))
        raw_sl = min(res_candidates) if res_candidates else (entry + 1.5 * atr)
        sl_dist = min(max(raw_sl - entry, 0.5 * atr), 2.5 * atr)
        stop_loss = round(entry + sl_dist, 4)

        sup_candidates = [z.mid for z in analysis.support_zones if 0 < z.mid < entry]
        if analysis.forecast.horizons:
            p25 = float(analysis.forecast.horizons[-1].p25)
            if 0 < p25 < entry:
                sup_candidates.append(p25)
        max_tp = max(0.01, entry - max(min_rr * sl_dist, 2.0 * atr))
        raw_tp = min([max_tp] + sup_candidates) if sup_candidates else max_tp
        take_profit = round(max(0.01, min(raw_tp, max_tp)), 4)

    rr_ok, rr, rr_reason = compute_risk_reward_ratio(side, entry, stop_loss, take_profit)
    if not rr_ok:
        return None, rr_reason

    shares = calculate_position_size_shares(
        paper_equity=paper_equity,
        entry_price=entry,
        stop_loss=stop_loss,
    )
    if shares < 1:
        return None, "INSUFFICIENT_RISK_BUDGET_FOR_ONE_SHARE"

    rationale = (
        f"{STRATEGY_NAMES[strategy_id]} on {analysis.ticker} ({analysis.interval}) "
        f"under {analysis.regime} regime; bias={analysis.merged_bias} "
        f"(conf={analysis.merged_confidence_0_to_100:.1f}%, R:R={rr:.2f})."
    )
    setup = TradeSetup(
        symbol=analysis.ticker,
        timeframe=analysis.interval,
        strategy_id=strategy_id,
        side=side,
        entry_price=entry,
        stop_loss=stop_loss,
        take_profit=take_profit,
        risk_reward_ratio=rr,
        position_size_shares=shares,
        confidence=float(analysis.merged_confidence_0_to_100),
        rationale=rationale,
    )
    return setup, "OK"


def validate_trade_setup(
    setup: TradeSetup,
    paper_equity: float,
) -> Tuple[bool, str]:
    """Validate mandatory bracket, R:R >= 1.5, and 1% max paper equity risk."""
    rr_ok, rr, rr_reason = compute_risk_reward_ratio(
        setup.side, setup.entry_price, setup.stop_loss, setup.take_profit
    )
    if not rr_ok:
        return False, rr_reason

    if setup.position_size_shares < 1:
        return False, "INVALID_POSITION_SIZE: position_size_shares must be >= 1."

    risk_dollars = abs(setup.entry_price - setup.stop_loss) * setup.position_size_shares
    max_risk_dollars = float(paper_equity) * MAX_RISK_PER_TRADE_PCT
    if paper_equity <= 0 or risk_dollars > (max_risk_dollars + 1e-6):
        return (
            False,
            f"RISK_LIMIT_BREACH: trade risk ${risk_dollars:.2f} exceeds 1% equity budget ${max_risk_dollars:.2f}.",
        )
    return True, "OK"


def evaluate_risk_guardrails(
    *,
    paper_equity: float,
    day_start_equity: Optional[float] = None,
    daily_drawdown_pct: Optional[float] = None,
    open_positions_count: int = 0,
    freshness: Optional[Dict[str, Any]] = None,
    bars: Optional[pd.DataFrame] = None,
    timeframe: str = "1h",
    strict_cloud: bool = True,
    storage: Optional[StorageBackend] = None,
    kill_switch_sentinel_paths: Optional[Sequence[str]] = None,
    alerts_kill_switch_path: Path = ALERTS_KILL_SWITCH_PATH,
) -> Tuple[bool, str, Optional[StorageBackend]]:
    """
    Evaluate all hard paper-risk guardrails fail-closed:
      1. Paper-only environment enforcement (TRADING_MODE=paper, LIVE_TRADING_ENABLED=false)
      2. Active TRADING_KILL_SWITCH / sentinel check
      3. Max 2% daily drawdown -> trips kill switch + writes alerts/KILL_SWITCH
      4. Max 5 concurrent open positions
      5. Bar freshness check (rejects STALE_DATA)
      6. Strict cloud storage resolution (rejects if get_storage(strict_cloud=True) fails)
    """
    enforce_paper_safety_env()
    validate_trading_mode_guard(is_paper=True, base_url="https://paper-api.alpaca.markets", allow_live=False)

    killed, kill_reason = is_kill_switch_active(sentinel_paths=kill_switch_sentinel_paths)
    if killed:
        return False, f"KILL_SWITCH_ACTIVE: {kill_reason}", storage

    # Daily drawdown check (>= 2% trips kill switch)
    dd_pct = daily_drawdown_pct
    if dd_pct is None and day_start_equity is not None and day_start_equity > 0:
        dd_pct = max(0.0, (float(day_start_equity) - float(paper_equity)) / float(day_start_equity))
    if dd_pct is not None and float(dd_pct) >= MAX_DAILY_DRAWDOWN_PCT:
        reason = f"Daily drawdown {float(dd_pct) * 100:.2f}% >= {MAX_DAILY_DRAWDOWN_PCT * 100:.1f}% limit."
        trip_kill_switch(reason=reason, sentinel_path=alerts_kill_switch_path, set_env=True)
        return False, f"DAILY_DRAWDOWN_LIMIT_BREACHED: {reason}", storage

    if int(open_positions_count) >= MAX_CONCURRENT_POSITIONS:
        return (
            False,
            f"MAX_CONCURRENT_POSITIONS_REACHED: {open_positions_count} >= {MAX_CONCURRENT_POSITIONS}.",
            storage,
        )

    fresh = freshness
    if fresh is None and bars is not None:
        fresh = check_bar_freshness(bars, interval=timeframe)
    if fresh is None or not bool(fresh.get("ok", False)) or fresh.get("status") == "STALE_DATA":
        reason = (fresh or {}).get("reason") or "STALE_DATA"
        return False, f"STALE_DATA: {reason}", storage

    resolved_storage = storage
    if resolved_storage is None:
        try:
            resolved_storage = get_storage(strict_cloud=strict_cloud)
        except StorageUnavailableError as exc:
            return False, f"STRICT_CLOUD_STORAGE_UNAVAILABLE: {exc}", None
        except Exception as exc:
            return False, f"STORAGE_ERROR: {exc}", None

    return True, "OK", resolved_storage


def _record_analysis_audit(
    storage: StorageBackend,
    analysis: ChartAnalysisResult,
    lookback: str,
    strategy_id: str,
) -> Optional[int]:
    """Persist ChartAnalysisResult into `chart_analyses` for the learning loop."""
    payload = {
        "ticker": analysis.ticker,
        "timeframe": analysis.interval,
        "lookback": lookback,
        "regime": analysis.regime,
        "patterns_json": [p.model_dump() for p in analysis.patterns],
        "sr_zones_json": {
            "support": [z.model_dump() for z in analysis.support_zones],
            "resistance": [z.model_dump() for z in analysis.resistance_zones],
        },
        "forecast_json": analysis.forecast.model_dump(),
        "vision_review_json": analysis.vision_review.model_dump(),
        "provider_used": analysis.vision_review.provider_used,
        "strategy_selected": strategy_id,
        "created_at": analysis.as_of_utc,
    }
    return storage.record_chart_analysis(payload)


def _execute_paper_bracket_order(
    setup: TradeSetup,
    *,
    paper_engine: PaperTradingEngine,
    storage: StorageBackend,
    ledger: ProvenanceLedger = DEFAULT_STRATEGY_LEDGER,
    current_time: Optional[dt.datetime] = None,
    desk_v2_config: Optional[Any] = None,
    shadow_log_path: Optional[Union[str, Path]] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Execute a paper-only bracket order through:
      1. `JournalGate.validate_trade`
      2. Desk V2 Shadow Mode check (`ChartEngine` sleeve -> log hypothetical fill if shadow)
      3. Deterministic `client_order_id`
      4. `PaperTradingEngine.execute_trade` (with hard SL/TP + enforce_journal_gate=True)
      5. HMAC-signed `ProvenanceLedger` entry + `storage.record_trade`
    """
    enforce_paper_safety_env()
    pf = paper_engine.load_portfolio()
    total_equity = float(pf.get("total_equity", paper_engine.initial_capital))
    order_cost = round(float(setup.position_size_shares) * float(setup.entry_price), 2)
    review_date = (dt.date.today() + dt.timedelta(days=14)).isoformat()
    invalidation = (
        f"Hard stop-loss at ${setup.stop_loss:.2f} / take-profit at ${setup.take_profit:.2f} "
        f"(strategy={setup.strategy_id})"
    )

    gate_ok, gate_msg, gate_data = JournalGate.validate_trade(
        thesis=setup.rationale,
        invalidation_condition=invalidation,
        order_cost=order_cost,
        total_equity=total_equity,
        review_date=review_date,
        max_position_size_pct=paper_engine.max_position_size_pct,
    )
    if not gate_ok:
        return False, gate_msg, gate_data

    bucket = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M")
    tenant_id = getattr(storage, "tenant_id", "default")
    client_order_id = generate_client_order_id(
        tenant_id=tenant_id,
        mode="paper",
        strategy_name=setup.strategy_id,
        ticker=setup.symbol,
        side=setup.side,
        qty=float(setup.position_size_shares),
        run_id=bucket,
    )

    from tools.desk_config import load_desk_v2_config
    from tools.sleeve_tracker import ShadowSleeveEngine

    desk_cfg = desk_v2_config or load_desk_v2_config()
    eff_horizon = "intraday" if str(setup.timeframe or "").lower() in ("1m", "2m", "5m", "15m", "30m") else "swing"
    if desk_cfg.is_sleeve_shadow("ChartEngine"):
        shadow_engine = ShadowSleeveEngine(config=desk_cfg, shadow_log_path=shadow_log_path)
        shadow_rec = shadow_engine.log_hypothetical_entry(
            symbol=setup.symbol,
            side=setup.side,
            quantity=float(setup.position_size_shares),
            price=float(setup.entry_price),
            signal_source="ChartEngine",
            horizon=eff_horizon,
            stop_loss_price=float(setup.stop_loss),
            take_profit_price=float(setup.take_profit),
            strategy_type=STRATEGY_NAMES.get(setup.strategy_id, setup.strategy_id),
            thesis=setup.rationale,
        )
        return True, f"SHADOW_OPEN logged for {setup.symbol} (ChartEngine)", {
            "client_order_id": f"shadow-{shadow_rec['trade_uuid'][:12]}",
            "ledger_id": "SHADOW_MODE",
            "execution": shadow_rec,
            "shadow": True,
        }

    exec_ok, exec_msg, exec_meta = paper_engine.execute_trade(
        symbol=setup.symbol,
        asset_class="Equities",
        side=setup.side,
        quantity=float(setup.position_size_shares),
        price=float(setup.entry_price),
        strategy_type=STRATEGY_NAMES.get(setup.strategy_id, setup.strategy_id),
        stop_loss_price=float(setup.stop_loss),
        take_profit_price=float(setup.take_profit),
        enforce_market_hours=False,
        queue_if_closed=False,
        current_time=current_time,
        thesis=setup.rationale,
        invalidation_condition=invalidation,
        review_date=review_date,
        enforce_journal_gate=True,
        signal_source="ChartEngine",
        horizon=eff_horizon,
    )
    if not exec_ok:
        return False, exec_msg, exec_meta

    ledger_id = ledger.record(
        tool="ChartStrategyEngine.PAPER_BRACKET_ORDER",
        inputs={
            "symbol": setup.symbol,
            "timeframe": setup.timeframe,
            "strategy_id": setup.strategy_id,
            "side": setup.side,
            "qty": setup.position_size_shares,
            "entry": setup.entry_price,
            "stop_loss": setup.stop_loss,
            "take_profit": setup.take_profit,
            "client_order_id": client_order_id,
        },
        output={"status": "EXECUTED", "paper_only": True, "client_order_id": client_order_id},
        source="tools/chart_strategy_engine.py",
        ticker=setup.symbol,
    )

    storage.record_trade(
        {
            "client_order_id": client_order_id,
            "mode": "paper",
            "ticker": setup.symbol,
            "side": setup.side,
            "quantity": float(setup.position_size_shares),
            "entry_price": float(setup.entry_price),
            "stop_loss": float(setup.stop_loss),
            "take_profit": float(setup.take_profit),
            "status": "EXECUTED",
            "strategy_name": setup.strategy_id,
            "rationale": setup.rationale,
            "metadata": {
                "timeframe": setup.timeframe,
                "risk_reward_ratio": setup.risk_reward_ratio,
                "ledger_id": ledger_id,
            },
        }
    )

    return True, exec_msg, {
        "client_order_id": client_order_id,
        "ledger_id": ledger_id,
        "execution": exec_meta,
    }


def process_chart_analysis(
    analysis: ChartAnalysisResult,
    *,
    paper_engine: PaperTradingEngine,
    lookback: str = "3mo",
    day_start_equity: Optional[float] = None,
    daily_drawdown_pct: Optional[float] = None,
    strict_cloud: bool = True,
    storage: Optional[StorageBackend] = None,
    config: Optional[Dict[str, Any]] = None,
    kill_switch_sentinel_paths: Optional[Sequence[str]] = None,
    alerts_kill_switch_path: Path = ALERTS_KILL_SWITCH_PATH,
    current_time: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """
    Evaluate a `ChartAnalysisResult`, enforce all paper risk guardrails,
    log the analysis to `chart_analyses`, and either:
      - Stage in `pending_trade_setups` as `PENDING_APPROVAL` (Semi-Auto default), OR
      - Auto-submit paper bracket order via `JournalGate` (per-ticker `auto_paper_enabled`).
    """
    pf = paper_engine.load_portfolio()
    paper_equity = float(pf.get("total_equity", paper_engine.initial_capital))
    open_positions_count = len(pf.get("positions", []))

    guard_ok, guard_reason, resolved_storage = evaluate_risk_guardrails(
        paper_equity=paper_equity,
        day_start_equity=day_start_equity,
        daily_drawdown_pct=daily_drawdown_pct,
        open_positions_count=open_positions_count,
        freshness=analysis.freshness,
        timeframe=analysis.interval,
        strict_cloud=strict_cloud,
        storage=storage,
        kill_switch_sentinel_paths=kill_switch_sentinel_paths,
        alerts_kill_switch_path=alerts_kill_switch_path,
    )
    if not guard_ok or resolved_storage is None:
        return {
            "ok": False,
            "status": "BLOCKED",
            "reason": guard_reason,
            "symbol": analysis.ticker,
        }

    strategy_id = select_strategy_for_analysis(analysis)
    analysis_id = _record_analysis_audit(
        resolved_storage, analysis=analysis, lookback=lookback, strategy_id=strategy_id
    )

    setup, setup_reason = build_trade_setup(analysis, paper_equity=paper_equity)
    if setup is None:
        return {
            "ok": False,
            "status": "REJECTED_SETUP",
            "reason": setup_reason,
            "symbol": analysis.ticker,
            "analysis_id": analysis_id,
        }

    valid_ok, valid_reason = validate_trade_setup(setup, paper_equity=paper_equity)
    if not valid_ok:
        return {
            "ok": False,
            "status": "REJECTED_GUARDRAIL",
            "reason": valid_reason,
            "symbol": analysis.ticker,
            "analysis_id": analysis_id,
        }

    cfg = config if config is not None else load_chart_desk_config()
    eff = get_effective_ticker_timeframe(setup.symbol, config=cfg)
    auto_paper = bool(eff.get("auto_paper_enabled", False))

    if not auto_paper:
        setup_id = resolved_storage.record_pending_setup(
            {
                "symbol": setup.symbol,
                "timeframe": setup.timeframe,
                "strategy_id": setup.strategy_id,
                "side": setup.side,
                "entry": setup.entry_price,
                "stop_loss": setup.stop_loss,
                "take_profit": setup.take_profit,
                "qty": setup.position_size_shares,
                "status": "PENDING_APPROVAL",
            }
        )
        return {
            "ok": True,
            "status": "PENDING_APPROVAL",
            "mode": "semi_auto",
            "setup_id": setup_id,
            "analysis_id": analysis_id,
            "setup": setup.model_dump(),
        }

    exec_ok, exec_msg, exec_meta = _execute_paper_bracket_order(
        setup,
        paper_engine=paper_engine,
        storage=resolved_storage,
        current_time=current_time,
    )
    if not exec_ok:
        return {
            "ok": False,
            "status": "EXECUTION_FAILED",
            "reason": exec_msg,
            "symbol": setup.symbol,
            "analysis_id": analysis_id,
            "setup": setup.model_dump(),
        }

    setup_id = resolved_storage.record_pending_setup(
        {
            "symbol": setup.symbol,
            "timeframe": setup.timeframe,
            "strategy_id": setup.strategy_id,
            "side": setup.side,
            "entry": setup.entry_price,
            "stop_loss": setup.stop_loss,
            "take_profit": setup.take_profit,
            "qty": setup.position_size_shares,
            "status": "EXECUTED",
            "client_order_id": exec_meta["client_order_id"],
            "decided_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
    )
    return {
        "ok": True,
        "status": "EXECUTED",
        "mode": "auto_paper",
        "setup_id": setup_id,
        "analysis_id": analysis_id,
        "client_order_id": exec_meta["client_order_id"],
        "ledger_id": exec_meta["ledger_id"],
        "setup": setup.model_dump(),
    }


def approve_pending_setup(
    setup_id: int,
    *,
    paper_engine: PaperTradingEngine,
    freshness: Optional[Dict[str, Any]] = None,
    day_start_equity: Optional[float] = None,
    daily_drawdown_pct: Optional[float] = None,
    strict_cloud: bool = True,
    storage: Optional[StorageBackend] = None,
    kill_switch_sentinel_paths: Optional[Sequence[str]] = None,
    alerts_kill_switch_path: Path = ALERTS_KILL_SWITCH_PATH,
    current_time: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """Approve a staged `PENDING_APPROVAL` setup and route it through `JournalGate` + paper execution."""
    pf = paper_engine.load_portfolio()
    paper_equity = float(pf.get("total_equity", paper_engine.initial_capital))
    open_positions_count = len(pf.get("positions", []))

    effective_freshness = freshness if freshness is not None else {"ok": True, "status": "APPROVED_BY_OPERATOR"}
    guard_ok, guard_reason, resolved_storage = evaluate_risk_guardrails(
        paper_equity=paper_equity,
        day_start_equity=day_start_equity,
        daily_drawdown_pct=daily_drawdown_pct,
        open_positions_count=open_positions_count,
        freshness=effective_freshness,
        strict_cloud=strict_cloud,
        storage=storage,
        kill_switch_sentinel_paths=kill_switch_sentinel_paths,
        alerts_kill_switch_path=alerts_kill_switch_path,
    )
    if not guard_ok or resolved_storage is None:
        return {"ok": False, "status": "BLOCKED", "reason": guard_reason, "setup_id": setup_id}

    rows = resolved_storage.fetch_pending_setups(limit=500)
    target = next((r for r in rows if int(r["id"]) == int(setup_id)), None)
    if target is None:
        return {"ok": False, "status": "NOT_FOUND", "reason": f"Setup {setup_id} not found."}
    if target["status"] != "PENDING_APPROVAL":
        return {
            "ok": False,
            "status": "INVALID_STATE",
            "reason": f"Setup {setup_id} has status {target['status']}, expected PENDING_APPROVAL.",
        }

    setup = TradeSetup(
        symbol=target["symbol"],
        timeframe=target["timeframe"],
        strategy_id=target["strategy_id"],
        side=target["side"],
        entry_price=float(target["entry"]),
        stop_loss=float(target["stop_loss"]),
        take_profit=float(target["take_profit"]),
        risk_reward_ratio=round(
            abs(float(target["take_profit"]) - float(target["entry"]))
            / max(1e-9, abs(float(target["entry"]) - float(target["stop_loss"]))),
            4,
        ),
        position_size_shares=int(target["qty"]),
        confidence=70.0,
        rationale=(
            f"Operator-approved {STRATEGY_NAMES.get(target['strategy_id'], target['strategy_id'])} "
            f"setup #{setup_id} for {target['symbol']} ({target['timeframe']})."
        ),
    )

    valid_ok, valid_reason = validate_trade_setup(setup, paper_equity=paper_equity)
    if not valid_ok:
        return {"ok": False, "status": "REJECTED_GUARDRAIL", "reason": valid_reason, "setup_id": setup_id}

    exec_ok, exec_msg, exec_meta = _execute_paper_bracket_order(
        setup,
        paper_engine=paper_engine,
        storage=resolved_storage,
        current_time=current_time,
    )
    if not exec_ok:
        return {"ok": False, "status": "EXECUTION_FAILED", "reason": exec_msg, "setup_id": setup_id}

    updated = resolved_storage.update_pending_setup_status(
        setup_id=int(setup_id),
        status="EXECUTED",
        client_order_id=exec_meta["client_order_id"],
    )
    return {
        "ok": True,
        "status": "EXECUTED",
        "setup_id": setup_id,
        "client_order_id": exec_meta["client_order_id"],
        "ledger_id": exec_meta["ledger_id"],
        "record": updated,
    }


def reject_pending_setup(
    setup_id: int,
    *,
    strict_cloud: bool = True,
    storage: Optional[StorageBackend] = None,
) -> Dict[str, Any]:
    """Reject a staged `PENDING_APPROVAL` setup."""
    resolved_storage = storage
    if resolved_storage is None:
        try:
            resolved_storage = get_storage(strict_cloud=strict_cloud)
        except Exception as exc:
            return {"ok": False, "status": "STORAGE_ERROR", "reason": str(exc)}

    updated = resolved_storage.update_pending_setup_status(setup_id=int(setup_id), status="REJECTED")
    if updated is None:
        return {"ok": False, "status": "NOT_FOUND", "reason": f"Setup {setup_id} not found."}
    return {"ok": True, "status": "REJECTED", "setup_id": setup_id, "record": updated}


def run_chart_strategy_cycle(
    *,
    paper_engine: PaperTradingEngine,
    tickers: Optional[List[str]] = None,
    strict_cloud: bool = True,
    storage: Optional[StorageBackend] = None,
    enable_vision: bool = False,
    now_utc: Optional[dt.datetime] = None,
    allow_after_hours: bool = False,
) -> Dict[str, Any]:
    """
    Daemon-callable paper-mode cycle:
      - Respects TRADING_KILL_SWITCH
      - Enforces hard 15:25 ET EOD new-entry cutoff
      - Uses strict_cloud=True when Supabase is configured
      - Evaluates configured auto_paper_enabled tickers (or explicit `tickers`)
    """
    enforce_paper_safety_env()
    killed, kill_reason = is_kill_switch_active()
    if killed:
        return {"ok": False, "status": "BLOCKED_BY_KILL_SWITCH", "reason": kill_reason, "results": []}

    from tools.desk_config import load_desk_v2_config
    from tools.risk_budget import is_eod_entry_cutoff_active

    desk_cfg = load_desk_v2_config()
    eod_blocked, eod_reason = is_eod_entry_cutoff_active(
        now_et=now_utc,
        cutoff_hhmm=desk_cfg.eod_entry_cutoff_et,
        allow_after_hours=allow_after_hours,
    )
    if eod_blocked:
        return {"ok": True, "status": "BLOCKED_EOD_CUTOFF", "reason": eod_reason, "results": []}

    resolved_storage = storage
    if resolved_storage is None:
        try:
            resolved_storage = get_storage(strict_cloud=strict_cloud)
        except Exception as exc:
            return {"ok": False, "status": "STORAGE_UNAVAILABLE", "reason": str(exc), "results": []}

    cfg = load_chart_desk_config()
    target_tickers = tickers
    if target_tickers is None:
        auto_map = cfg.get("auto_paper_enabled") or {}
        target_tickers = [sym for sym, enabled in auto_map.items() if enabled]

    if not target_tickers:
        return {"ok": True, "status": "NO_ACTIVE_TICKERS", "results": []}

    results: List[Dict[str, Any]] = []
    for sym in target_tickers:
        try:
            eff = get_effective_ticker_timeframe(sym, config=cfg)
            analysis = analyze_ticker_chart(
                ticker=eff["ticker"],
                interval=eff["execution_tf"],
                lookback=eff["lookback"],
                start_date=eff.get("start_date"),
                end_date=eff.get("end_date"),
                enable_vision=enable_vision,
                now_utc=now_utc,
            )
            outcome = process_chart_analysis(
                analysis,
                paper_engine=paper_engine,
                lookback=eff["lookback"],
                strict_cloud=strict_cloud,
                storage=resolved_storage,
                config=cfg,
                current_time=now_utc,
            )
            results.append(outcome)
        except Exception as exc:
            logger.warning("Chart strategy cycle failed for %s: %s", sym, exc)
            results.append({"ok": False, "status": "ERROR", "symbol": sym, "reason": str(exc)})

    return {"ok": True, "status": "COMPLETED", "results": results}
