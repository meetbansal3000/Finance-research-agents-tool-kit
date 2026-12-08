"""
50/200-Day Moving Average Crossover Backtest Engine (Fast-Path Quant Module).
Enforces strict t-1 -> t execution (zero look-ahead bias), warmup-aligned
Buy-and-Hold benchmarking, exact multiplicative transaction costs, and
full institutional performance telemetry.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List

import numpy as np
import pandas as pd

TRADING_DAYS_PER_YEAR = 252


@dataclass(frozen=True)
class PerformanceMetrics:
    total_return: float
    cagr: float
    annualized_volatility: float
    sharpe_ratio: float
    sortino_ratio: float
    max_drawdown: float
    max_drawdown_duration_days: int
    calmar_ratio: float
    time_in_market: float
    total_trades: int
    win_rate: float
    profit_factor: float
    avg_trade_return: float


@dataclass
class MACrossoverResult:
    ticker: str
    fast_window: int
    slow_window: int
    initial_capital: float
    cost_bps_per_side: float
    risk_free_rate: float
    timeseries: pd.DataFrame
    trades: pd.DataFrame
    strategy_metrics: PerformanceMetrics
    benchmark_metrics: PerformanceMetrics


def _compute_performance_metrics(
    equity_anchored: pd.Series,
    daily_returns: pd.Series,
    position: pd.Series,
    trades: pd.DataFrame,
    risk_free_rate: float,
) -> PerformanceMetrics:
    n_days = len(daily_returns)
    if n_days == 0:
        raise ValueError("Cannot compute metrics on an empty return series.")

    start_eq = float(equity_anchored.iloc[0])
    end_eq = float(equity_anchored.iloc[-1])
    total_return = end_eq / start_eq - 1.0
    years = n_days / TRADING_DAYS_PER_YEAR
    cagr = (end_eq / start_eq) ** (1.0 / years) - 1.0 if years > 0 else 0.0

    daily_std = float(daily_returns.std(ddof=1)) if n_days > 1 else 0.0
    ann_vol = daily_std * np.sqrt(TRADING_DAYS_PER_YEAR)

    rf_daily = risk_free_rate / TRADING_DAYS_PER_YEAR
    excess = daily_returns - rf_daily
    sharpe = (
        float(excess.mean()) / daily_std * np.sqrt(TRADING_DAYS_PER_YEAR)
        if daily_std > 1e-12
        else 0.0
    )

    downside = np.minimum(excess.to_numpy(dtype=float), 0.0)
    downside_dev = float(np.sqrt(np.mean(downside ** 2)))
    sortino = (
        float(excess.mean()) / downside_dev * np.sqrt(TRADING_DAYS_PER_YEAR)
        if downside_dev > 1e-12
        else 0.0
    )

    running_max = equity_anchored.cummax()
    dd = equity_anchored / running_max - 1.0
    max_dd = float(dd.min())

    max_dur = 0
    curr_dur = 0
    for is_uw in (dd.iloc[1:] < 0.0).to_numpy():
        if is_uw:
            curr_dur += 1
            if curr_dur > max_dur:
                max_dur = curr_dur
        else:
            curr_dur = 0

    calmar = cagr / abs(max_dd) if abs(max_dd) > 1e-12 else 0.0
    time_in_market = float(position.mean())

    n_trades = len(trades)
    if n_trades > 0:
        wins = trades[trades["net_return"] > 0.0]
        losses = trades[trades["net_return"] <= 0.0]
        win_rate = float(len(wins) / n_trades)
        gross_profit = float(wins["net_pnl"].sum())
        gross_loss = abs(float(losses["net_pnl"].sum()))
        profit_factor = (
            gross_profit / gross_loss
            if gross_loss > 1e-12
            else (float("inf") if gross_profit > 0.0 else 0.0)
        )
        avg_trade_return = float(trades["net_return"].mean())
    else:
        win_rate = 0.0
        profit_factor = 0.0
        avg_trade_return = 0.0

    return PerformanceMetrics(
        total_return=float(total_return),
        cagr=float(cagr),
        annualized_volatility=float(ann_vol),
        sharpe_ratio=float(sharpe),
        sortino_ratio=float(sortino),
        max_drawdown=float(max_dd),
        max_drawdown_duration_days=int(max_dur),
        calmar_ratio=float(calmar),
        time_in_market=float(time_in_market),
        total_trades=int(n_trades),
        win_rate=float(win_rate),
        profit_factor=float(profit_factor),
        avg_trade_return=float(avg_trade_return),
    )


def run_ma_crossover_backtest(
    prices: pd.Series,
    ticker: str = "ASSET",
    fast_window: int = 50,
    slow_window: int = 200,
    initial_capital: float = 100000.0,
    slippage_bps: float = 5.0,
    commission_bps: float = 1.0,
    risk_free_rate: float = 0.04,
    cash_earns_rf: bool = False,
) -> MACrossoverResult:
    """
    Execute a strict no-lookahead Moving Average Crossover backtest.

    Signal rule:
        signal[t]   = 1 if SMA_fast[t] > SMA_slow[t] else 0
        position[t] = signal[t - 1]  (decided at t-1 close, held over [t-1, t])

    Transaction costs:
        Applied multiplicatively on entry/exit turnover:
            (1 + r_gross) * (1 - |pos[t] - pos[t-1]| * cost_rate) - 1
    """
    if fast_window <= 0 or slow_window <= 0 or fast_window >= slow_window:
        raise ValueError("Require 0 < fast_window < slow_window.")
    if initial_capital <= 0.0:
        raise ValueError("initial_capital must be positive.")

    close = prices.dropna().sort_index().astype(float)
    if len(close) <= slow_window + 5:
        raise ValueError(f"Need more than {slow_window + 5} price bars, got {len(close)}.")

    df = pd.DataFrame({"close": close})
    df["sma_fast"] = df["close"].rolling(window=fast_window, min_periods=fast_window).mean()
    df["sma_slow"] = df["close"].rolling(window=slow_window, min_periods=slow_window).mean()

    df["signal"] = (df["sma_fast"] > df["sma_slow"]).astype(int)
    df["position"] = df["signal"].shift(1)
    df["asset_return"] = df["close"].pct_change()

    pre_eval_close = float(df["close"].iloc[slow_window - 1])
    eval_df = df.iloc[slow_window:].copy()
    eval_df["position"] = eval_df["position"].astype(int)

    prev_pos = eval_df["position"].shift(1).fillna(0).astype(int)
    eval_df["turnover"] = (eval_df["position"] - prev_pos).abs()

    cost_bps_per_side = float(slippage_bps + commission_bps)
    cost_rate = cost_bps_per_side / 10000.0
    rf_daily = risk_free_rate / TRADING_DAYS_PER_YEAR

    raw_strat_ret = eval_df["position"] * eval_df["asset_return"]
    if cash_earns_rf:
        raw_strat_ret = raw_strat_ret + (1 - eval_df["position"]) * rf_daily

    eval_df["strategy_return"] = (1.0 + raw_strat_ret) * (1.0 - eval_df["turnover"] * cost_rate) - 1.0
    eval_df["bh_return"] = eval_df["asset_return"]

    eval_df["strategy_equity"] = initial_capital * (1.0 + eval_df["strategy_return"]).cumprod()
    eval_df["bh_equity"] = initial_capital * (1.0 + eval_df["bh_return"]).cumprod()

    eval_df["strategy_dd"] = eval_df["strategy_equity"] / eval_df["strategy_equity"].cummax() - 1.0
    eval_df["bh_dd"] = eval_df["bh_equity"] / eval_df["bh_equity"].cummax() - 1.0

    pos_diff = eval_df["position"] - prev_pos
    eval_df["event"] = np.where(pos_diff == 1, "BUY", np.where(pos_diff == -1, "SELL", ""))

    trade_rows = []
    in_trade = False
    entry_date = None
    entry_price = 0.0
    entry_equity = 0.0
    entry_idx = 0

    dates_idx = eval_df.index
    closes_arr = eval_df["close"].to_numpy()
    pos_arr = eval_df["position"].to_numpy()
    eq_arr = eval_df["strategy_equity"].to_numpy()

    for i in range(len(eval_df)):
        if not in_trade and pos_arr[i] == 1:
            in_trade = True
            entry_date = dates_idx[i]
            ref_price = pre_eval_close if i == 0 else float(closes_arr[i - 1])
            entry_price = ref_price * (1.0 + cost_rate)
            entry_equity = initial_capital if i == 0 else float(eq_arr[i - 1])
            entry_idx = i
        elif in_trade and pos_arr[i] == 0:
            exit_date = dates_idx[i]
            exit_price = float(closes_arr[i - 1]) * (1.0 - cost_rate)
            exit_equity = float(eq_arr[i])
            trade_rows.append(
                {
                    "entry_date": entry_date,
                    "exit_date": exit_date,
                    "entry_price": round(entry_price, 4),
                    "exit_price": round(exit_price, 4),
                    "holding_days": i - entry_idx,
                    "net_return": exit_price / entry_price - 1.0,
                    "net_pnl": exit_equity - entry_equity,
                    "status": "CLOSED",
                }
            )
            in_trade = False

    if in_trade:
        exit_date = dates_idx[-1]
        exit_price = float(closes_arr[-1])
        exit_equity = float(eq_arr[-1])
        trade_rows.append(
            {
                "entry_date": entry_date,
                "exit_date": exit_date,
                "entry_price": round(entry_price, 4),
                "exit_price": round(exit_price, 4),
                "holding_days": len(eval_df) - entry_idx,
                "net_return": exit_price / entry_price - 1.0,
                "net_pnl": exit_equity - entry_equity,
                "status": "OPEN",
            }
        )

    trades_df = pd.DataFrame(trade_rows)

    strat_eq_anchored = pd.concat(
        [pd.Series([initial_capital]), eval_df["strategy_equity"].reset_index(drop=True)],
        ignore_index=True,
    )
    bh_eq_anchored = pd.concat(
        [pd.Series([initial_capital]), eval_df["bh_equity"].reset_index(drop=True)],
        ignore_index=True,
    )

    strategy_metrics = _compute_performance_metrics(
        equity_anchored=strat_eq_anchored,
        daily_returns=eval_df["strategy_return"],
        position=eval_df["position"],
        trades=trades_df,
        risk_free_rate=risk_free_rate,
    )
    bh_trades = pd.DataFrame(
        [
            {
                "entry_date": dates_idx[0],
                "exit_date": dates_idx[-1],
                "entry_price": pre_eval_close,
                "exit_price": float(closes_arr[-1]),
                "holding_days": len(eval_df),
                "net_return": float(bh_eq_anchored.iloc[-1] / initial_capital - 1.0),
                "net_pnl": float(bh_eq_anchored.iloc[-1] - initial_capital),
                "status": "HOLD",
            }
        ]
    )
    benchmark_metrics = _compute_performance_metrics(
        equity_anchored=bh_eq_anchored,
        daily_returns=eval_df["bh_return"],
        position=pd.Series(1, index=eval_df.index),
        trades=bh_trades,
        risk_free_rate=risk_free_rate,
    )

    return MACrossoverResult(
        ticker=ticker,
        fast_window=fast_window,
        slow_window=slow_window,
        initial_capital=initial_capital,
        cost_bps_per_side=cost_bps_per_side,
        risk_free_rate=risk_free_rate,
        timeseries=eval_df,
        trades=trades_df,
        strategy_metrics=strategy_metrics,
        benchmark_metrics=benchmark_metrics,
    )
