"""
tools/sleeve_tracker.py - Desk V2 Strategy Sleeve Attribution & Shadow Mode Engine.

Responsibilities:
- Canonical `signal_source` tagging (`ChartEngine`, `day-trader-skill ORB`,
  `Meridian Auto-Pilot`, `Manual`, fallback `Unattributed`) and `horizon`
  (`intraday` vs `swing`) on orders, open positions, and closed trades.
- Rolling per-sleeve performance metrics net of TCA v2 friction (win rate,
  payoff ratio, profit factor, net expectancy, max drawdown, Sharpe & Sortino
  guarded cleanly by `"Insufficient sample"` below sample thresholds).
- Shadow-mode execution logger writing hypothetical fills and exits to
  `journal/shadow_trades.jsonl` without submitting orders to Alpaca or
  mutating Meridian live capital.
"""

from __future__ import annotations

import datetime
import json
import math
import os
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from tools.desk_config import DeskV2Config, load_desk_v2_config
from tools.tca_model import TCAModelV2

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SHADOW_TRADES_LOG_PATH = PROJECT_ROOT / "journal" / "shadow_trades.jsonl"

CANONICAL_SIGNAL_SOURCES: Tuple[str, ...] = (
    "ChartEngine",
    "day-trader-skill ORB",
    "Meridian Auto-Pilot",
    "Manual",
)
VALID_HORIZONS: Tuple[str, ...] = ("intraday", "swing")
FALLBACK_SIGNAL_SOURCE = "Unattributed"

_SHADOW_LOCK = threading.Lock()


def normalize_signal_source(raw: Optional[str]) -> str:
    """Normalize a signal source string to canonical Desk V2 sleeve names."""
    txt = str(raw or "").strip()
    if not txt:
        return ""
    low = txt.lower()
    if "chart" in low:
        return "ChartEngine"
    if "orb" in low or "day-trader-skill" in low or "day_trader_skill" in low:
        return "day-trader-skill ORB"
    if "auto-pilot" in low or "autopilot" in low or "auto_pilot" in low:
        return "Meridian Auto-Pilot"
    if "manual" in low:
        return "Manual"
    return txt


def resolve_signal_source_and_horizon(
    strategy_type: str = "",
    *,
    signal_source: Optional[str] = None,
    horizon: Optional[str] = None,
    timeframe: str = "",
    config: Optional[DeskV2Config] = None,
) -> Tuple[str, str]:
    """
    Resolve canonical `(signal_source, horizon)` from explicit tags, strategy label,
    or configured sleeve defaults, falling back safely to `"Unattributed"` / `"swing"`.
    """
    cfg = config or load_desk_v2_config()
    src = normalize_signal_source(signal_source)

    if not src:
        strat_low = str(strategy_type or "").strip().lower()
        if any(k in strat_low for k in ("orb", "day-trade", "day trade", "scalp", "intraday momentum", "leveraged")):
            src = "day-trader-skill ORB"
        elif any(k in strat_low for k in ("chart", "pullback", "ema", "bollinger", "volatility expansion")):
            src = "ChartEngine"
        elif any(k in strat_low for k in ("auto-pilot", "autopilot", "mc auto-pilot", "meridian auto")):
            src = "Meridian Auto-Pilot"
        elif any(k in strat_low for k in ("manual", "standard", "discretionary", "research", "working order")):
            src = "Manual"
        else:
            src = FALLBACK_SIGNAL_SOURCE

    hz = str(horizon or "").strip().lower()
    if hz not in VALID_HORIZONS:
        tf_low = str(timeframe or "").strip().lower()
        strat_low = str(strategy_type or "").strip().lower()
        if tf_low in ("1m", "2m", "5m", "15m", "30m") or any(k in strat_low for k in ("intraday", "orb", "day-trade", "scalp")):
            hz = "intraday"
        else:
            sleeve_cfg = cfg.sleeves.get(src)
            hz = str(sleeve_cfg.horizon) if sleeve_cfg else "swing"

    return src, hz


def tag_trade_record(
    record: Dict[str, Any],
    *,
    signal_source: Optional[str] = None,
    horizon: Optional[str] = None,
    config: Optional[DeskV2Config] = None,
) -> Dict[str, Any]:
    """Return a copy of `record` enriched with canonical `signal_source` and `horizon`."""
    resolved_src, resolved_hz = resolve_signal_source_and_horizon(
        strategy_type=str(record.get("strategy_type") or record.get("strategy_name") or ""),
        signal_source=signal_source or record.get("signal_source"),
        horizon=horizon or record.get("horizon"),
        timeframe=str(record.get("timeframe") or ""),
        config=config,
    )
    out = dict(record)
    out["signal_source"] = resolved_src
    out["horizon"] = resolved_hz
    return out


def _extract_tca_and_pnl(trade: Dict[str, Any]) -> Tuple[float, float, float]:
    """Return `(gross_pnl, tca_drag_usd, net_pnl)` consistently across live & shadow trades."""
    entry_tca = float(
        trade.get("entry_tca_friction_usd")
        or (trade.get("entry_tca") or {}).get("total_friction_usd", 0.0)
        or (trade.get("tca") or {}).get("total_friction_usd", 0.0)
        or 0.0
    )
    exit_tca = float(
        trade.get("exit_tca_friction_usd")
        or (trade.get("exit_tca") or {}).get("total_friction_usd", 0.0)
        or 0.0
    )
    borrow = float(trade.get("borrow_cost", trade.get("accumulated_borrow_fees", 0.0)) or 0.0)
    tca_drag = round(entry_tca + exit_tca + borrow, 2)

    if trade.get("net_realized_pnl") is not None:
        net_pnl = float(trade["net_realized_pnl"])
    elif trade.get("net_pnl") is not None:
        net_pnl = float(trade["net_pnl"])
    else:
        net_pnl = float(trade.get("realized_pnl", 0.0) or 0.0)

    if trade.get("gross_realized_pnl") is not None:
        gross_pnl = float(trade["gross_realized_pnl"])
    elif trade.get("gross_pnl") is not None:
        gross_pnl = float(trade["gross_pnl"])
    else:
        gross_pnl = round(net_pnl + tca_drag, 2)

    return round(gross_pnl, 2), tca_drag, round(net_pnl, 2)


def _compute_max_drawdown_pct(net_pnls: Sequence[float], capital_base: float = 100_000.0) -> float:
    if not net_pnls:
        return 0.0
    base = max(1.0, float(capital_base))
    eq = base
    peak = base
    max_dd = 0.0
    for p in net_pnls:
        eq += float(p)
        if eq > peak:
            peak = eq
        if peak > 0:
            dd = (peak - eq) / peak
            if dd > max_dd:
                max_dd = dd
    return round(max_dd * 100.0, 2)


def _active_trading_days(trades: Sequence[Dict[str, Any]]) -> int:
    days = set()
    for t in trades:
        raw = str(t.get("closed_at") or t.get("timestamp") or t.get("opened_at") or "").strip()
        if len(raw) >= 10:
            days.add(raw[:10])
    return len(days)


def _compute_sleeve_metrics(
    trades: Sequence[Dict[str, Any]],
    *,
    signal_source: str,
    horizon: str,
    execution_mode: str,
    min_trades_for_stats: int = 10,
    min_days_for_stats: int = 5,
    capital_base: float = 100_000.0,
) -> Dict[str, Any]:
    count = len(trades)
    net_pnls: List[float] = []
    gross_total = 0.0
    tca_total = 0.0
    net_total = 0.0
    wins: List[float] = []
    losses: List[float] = []

    for tr in trades:
        g_p, tca_p, n_p = _extract_tca_and_pnl(tr)
        gross_total += g_p
        tca_total += tca_p
        net_total += n_p
        net_pnls.append(n_p)
        if n_p > 0:
            wins.append(n_p)
        elif n_p < 0:
            losses.append(abs(n_p))

    win_count = len(wins)
    loss_count = len(losses)
    win_rate = round((win_count / count) * 100.0, 2) if count > 0 else 0.0
    avg_win = round(float(np.mean(wins)), 2) if wins else 0.0
    avg_loss = round(float(np.mean(losses)), 2) if losses else 0.0
    payoff_ratio = round(avg_win / avg_loss, 2) if avg_loss > 0 else (round(avg_win, 2) if avg_win > 0 else 0.0)

    sum_wins = sum(wins)
    sum_losses = sum(losses)
    if sum_losses > 0:
        profit_factor: Any = round(sum_wins / sum_losses, 2)
    elif sum_wins > 0:
        profit_factor = round(sum_wins, 2)
    else:
        profit_factor = 0.0

    net_expectancy = round(net_total / count, 2) if count > 0 else 0.0
    max_dd_pct = _compute_max_drawdown_pct(net_pnls, capital_base=capital_base)

    active_days = _active_trading_days(trades)
    sufficient_sample = count >= int(min_trades_for_stats) or active_days >= int(min_days_for_stats)

    sharpe: Any = "Insufficient sample"
    sortino: Any = "Insufficient sample"
    if sufficient_sample and count >= 2:
        rets = np.asarray(net_pnls, dtype=float) / max(1.0, float(capital_base))
        std = float(np.std(rets, ddof=1))
        mean_r = float(np.mean(rets))
        ann_factor = math.sqrt(252.0)
        if std > 1e-12 and math.isfinite(mean_r / std):
            sharpe = round((mean_r / std) * ann_factor, 2)
        else:
            sharpe = 0.0

        downside = np.minimum(0.0, rets)
        down_dev = float(np.sqrt(np.mean(np.square(downside))))
        if down_dev > 1e-12 and math.isfinite(mean_r / down_dev):
            sortino = round((mean_r / down_dev) * ann_factor, 2)
        elif mean_r > 0:
            sortino = round(float(sharpe) if isinstance(sharpe, (int, float)) else 0.0, 2)
        else:
            sortino = 0.0

    return {
        "signal_source": signal_source,
        "horizon": horizon,
        "execution_mode": execution_mode,
        "trade_count": count,
        "active_days": active_days,
        "wins": win_count,
        "losses": loss_count,
        "win_rate": win_rate,
        "avg_win_usd": avg_win,
        "avg_loss_usd": avg_loss,
        "payoff_ratio": payoff_ratio,
        "profit_factor": profit_factor,
        "net_expectancy_usd": net_expectancy,
        "gross_pnl_usd": round(gross_total, 2),
        "tca_drag_usd": round(tca_total, 2),
        "net_pnl_usd": round(net_total, 2),
        "max_drawdown_pct": max_dd_pct,
        "sharpe": sharpe,
        "sortino": sortino,
        "sample_status": "SUFFICIENT" if sufficient_sample else "Insufficient sample",
    }


def compute_sleeve_attribution(
    *,
    closed_trades: Sequence[Dict[str, Any]] = (),
    shadow_trades: Sequence[Dict[str, Any]] = (),
    config: Optional[DeskV2Config] = None,
    min_trades_for_stats: int = 10,
    min_days_for_stats: int = 5,
    capital_base: float = 100_000.0,
) -> Dict[str, Any]:
    """
    Compute rolling attribution metrics grouped by `(signal_source, horizon, execution_mode)`
    across live closed trades and shadow closed executions.
    """
    cfg = config or load_desk_v2_config()
    buckets: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}

    for tr in closed_trades:
        tagged = tag_trade_record(tr, config=cfg)
        exec_mode = str(tr.get("execution_mode") or "live").lower()
        mode_lbl = "shadow" if exec_mode == "shadow" else "live"
        key = (tagged["signal_source"], tagged["horizon"], mode_lbl)
        buckets.setdefault(key, []).append(tagged)

    # Pair or read closed shadow trades (ignore pure open-entry notifications without closed P&L)
    for st_rec in shadow_trades:
        event = str(st_rec.get("event") or st_rec.get("status") or "").upper()
        has_closed_pnl = (
            "CLOSE" in event
            or st_rec.get("net_realized_pnl") is not None
            or st_rec.get("realized_pnl") is not None
            or st_rec.get("exit_price") is not None
        )
        if not has_closed_pnl:
            continue
        tagged = tag_trade_record(st_rec, config=cfg)
        key = (tagged["signal_source"], tagged["horizon"], "shadow")
        buckets.setdefault(key, []).append(tagged)

    rows: List[Dict[str, Any]] = []
    for (src, hz, mode_lbl), group_trades in sorted(buckets.items()):
        rows.append(
            _compute_sleeve_metrics(
                group_trades,
                signal_source=src,
                horizon=hz,
                execution_mode=mode_lbl,
                min_trades_for_stats=min_trades_for_stats,
                min_days_for_stats=min_days_for_stats,
                capital_base=capital_base,
            )
        )

    # Ensure canonical sleeves exist on leaderboard view for clarity (zero rows if no trades yet)
    seen_sources = {(r["signal_source"], r["execution_mode"]) for r in rows}
    leaderboard_rows = list(rows)
    for src in CANONICAL_SIGNAL_SOURCES:
        sleeve_cfg = cfg.sleeves.get(src)
        hz = str(sleeve_cfg.horizon) if sleeve_cfg else "swing"
        mode_lbl = "shadow" if cfg.is_sleeve_shadow(src) else "live"
        if (src, mode_lbl) not in seen_sources:
            leaderboard_rows.append(
                _compute_sleeve_metrics(
                    [],
                    signal_source=src,
                    horizon=hz,
                    execution_mode=mode_lbl,
                    min_trades_for_stats=min_trades_for_stats,
                    min_days_for_stats=min_days_for_stats,
                    capital_base=capital_base,
                )
            )

    total_live_net = round(sum(r["net_pnl_usd"] for r in rows if r["execution_mode"] == "live"), 2)
    total_shadow_net = round(sum(r["net_pnl_usd"] for r in rows if r["execution_mode"] == "shadow"), 2)
    total_tca_drag = round(sum(r["tca_drag_usd"] for r in rows), 2)

    return {
        "rows": rows,
        "leaderboard": leaderboard_rows,
        "summary": {
            "live_trades": sum(r["trade_count"] for r in rows if r["execution_mode"] == "live"),
            "shadow_trades": sum(r["trade_count"] for r in rows if r["execution_mode"] == "shadow"),
            "live_net_pnl_usd": total_live_net,
            "shadow_net_pnl_usd": total_shadow_net,
            "total_tca_drag_usd": total_tca_drag,
        },
    }


def append_shadow_trade(
    record: Dict[str, Any],
    *,
    log_path: Optional[os.PathLike[str] | str] = None,
) -> Path:
    """Append a hypothetical shadow execution/close record to `shadow_trades.jsonl` safely."""
    target = Path(log_path) if log_path is not None else DEFAULT_SHADOW_TRADES_LOG_PATH
    raw_t = str(target)
    if "\x00" in raw_t:
        raise ValueError("Invalid null byte in shadow_trades log_path")
    target_path = os.path.normpath(os.path.abspath(raw_t))
    base_dir = os.path.normpath(os.path.abspath(os.path.dirname(target_path)))
    if not target_path.startswith(base_dir + os.sep):
        raise ValueError(f"Unsafe shadow_trades path: {target_path!r}")
    payload = {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "mode": "shadow",
        **record,
    }
    line = json.dumps(payload, default=str) + "\n"
    with _SHADOW_LOCK:
        os.makedirs(base_dir, exist_ok=True)
        with open(target_path, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
    return Path(target_path)


class ShadowSleeveEngine:
    """Handles hypothetical shadow-mode entries & exits without touching Meridian/Alpaca capital."""

    def __init__(
        self,
        *,
        config: Optional[DeskV2Config] = None,
        shadow_log_path: Optional[os.PathLike[str] | str] = None,
    ):
        self.config = config or load_desk_v2_config()
        self.shadow_log_path = (
            Path(shadow_log_path)
            if shadow_log_path is not None
            else DEFAULT_SHADOW_TRADES_LOG_PATH
        )

    def is_shadow(self, signal_source: str) -> bool:
        return self.config.is_sleeve_shadow(signal_source)

    def log_hypothetical_entry(
        self,
        *,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
        signal_source: str,
        horizon: Optional[str] = None,
        stop_loss_price: Optional[float] = None,
        take_profit_price: Optional[float] = None,
        avg_volume: float = 1_000_000.0,
        recent_1m_volume: Optional[float] = None,
        live_bid: Optional[float] = None,
        live_ask: Optional[float] = None,
        strategy_type: str = "",
        thesis: str = "",
        risk_eval: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Simulate entry fill via TCA v2 and log `SHADOW_OPEN` to `shadow_trades.jsonl`."""
        src, hz = resolve_signal_source_and_horizon(
            strategy_type=strategy_type,
            signal_source=signal_source,
            horizon=horizon,
            config=self.config,
        )
        tca = TCAModelV2.calculate_execution_costs(
            asset_class="Equities",
            side=side,
            quantity=float(quantity),
            price=float(price),
            average_daily_volume=float(avg_volume),
            recent_1m_volume=recent_1m_volume,
            live_bid=live_bid,
            live_ask=live_ask,
            config=self.config,
        )
        tx_uuid = str(uuid.uuid4())
        rec = {
            "trade_uuid": tx_uuid,
            "event": "SHADOW_OPEN",
            "status": "SHADOW_OPEN",
            "mode": "shadow",
            "execution_mode": "shadow",
            "symbol": str(symbol).upper(),
            "side": str(side).upper(),
            "quantity": float(quantity),
            "entry_price": float(tca["effective_price"]),
            "benchmark_entry_price": float(price),
            "stop_loss_price": stop_loss_price,
            "take_profit_price": take_profit_price,
            "signal_source": src,
            "horizon": hz,
            "strategy_type": strategy_type or src,
            "entry_tca_friction_usd": float(tca["total_friction_usd"]),
            "spread_cost": float(tca["half_spread_cost_usd"]),
            "slippage_cost": float(tca["market_impact_slippage_usd"]),
            "tca": tca,
            "thesis": thesis,
            "risk_eval": risk_eval or {},
        }
        append_shadow_trade(rec, log_path=self.shadow_log_path)
        return rec

    def log_hypothetical_close(
        self,
        *,
        open_record: Dict[str, Any],
        exit_price: float,
        close_reason: str = "SHADOW_EXIT",
        days_held: float = 0.0,
    ) -> Dict[str, Any]:
        """Simulate exit fill via TCA v2 + borrow carry and log `SHADOW_CLOSE`."""
        sym = str(open_record.get("symbol") or "").upper()
        side = str(open_record.get("side") or "BUY").upper()
        qty = float(open_record.get("quantity") or 0.0)
        bench_entry = float(open_record.get("benchmark_entry_price") or open_record.get("entry_price") or exit_price)
        exit_side = "SELL" if side == "BUY" else "BUY"
        exit_tca = TCAModelV2.calculate_execution_costs(
            asset_class="Equities",
            side=exit_side,
            quantity=qty,
            price=float(exit_price),
            config=self.config,
        )
        entry_tca = open_record.get("tca") or {
            "total_friction_usd": float(open_record.get("entry_tca_friction_usd") or 0.0),
            "half_spread_cost_usd": float(open_record.get("spread_cost") or 0.0),
            "market_impact_slippage_usd": float(open_record.get("slippage_cost") or 0.0),
        }
        borrow = 0.0
        if side == "SELL" and days_held > 0.0:
            rate = float((open_record.get("tca") or {}).get("short_borrow_annual_rate") or self.config.short_borrow_annual_rate_general)
            borrow = TCAModelV2.accrue_short_borrow_cost(qty * bench_entry, days=float(days_held), annual_borrow_rate=rate)

        breakdown = TCAModelV2.compute_trade_pnl_breakdown(
            side=side,
            quantity=qty,
            multiplier=1.0,
            benchmark_entry_price=bench_entry,
            benchmark_exit_price=float(exit_price),
            entry_tca=entry_tca,
            exit_tca=exit_tca,
            borrow_cost=borrow,
        )
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        rec = {
            "trade_uuid": open_record.get("trade_uuid") or str(uuid.uuid4()),
            "event": "SHADOW_CLOSE",
            "status": "SHADOW_CLOSED",
            "mode": "shadow",
            "execution_mode": "shadow",
            "symbol": sym,
            "side": side,
            "quantity": qty,
            "entry_price": float(open_record.get("entry_price") or bench_entry),
            "benchmark_entry_price": bench_entry,
            "exit_price": float(exit_tca["effective_price"]),
            "benchmark_exit_price": float(exit_price),
            "signal_source": open_record.get("signal_source") or FALLBACK_SIGNAL_SOURCE,
            "horizon": open_record.get("horizon") or "swing",
            "strategy_type": open_record.get("strategy_type") or "",
            "close_reason": close_reason,
            "closed_at": now_iso,
            **breakdown,
            "net_realized_pnl": float(breakdown["net_pnl"]),
            "gross_realized_pnl": float(breakdown["gross_pnl"]),
        }
        append_shadow_trade(rec, log_path=self.shadow_log_path)
        return rec


def iter_canonical_sleeves() -> Iterable[str]:
    return CANONICAL_SIGNAL_SOURCES
