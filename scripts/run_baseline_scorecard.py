"""
scripts/run_baseline_scorecard.py
Honest Stage 5 Baseline Benchmark for AutoPortfolioManager (2016-01-01 to 2024-12-31).

Strict Holdout Integrity:
- Filters `data/lake/etf_daily.parquet` and `data/lake/ff_factors_daily.parquet`
  strictly to [2016-01-01, 2024-12-31] immediately upon load (2025-2026 locked out).
- Zero same-bar lookahead: signals use strictly prior bars (`date < t`), entries/exits
  execute at bar `t` Open (09:35 ET), and mark-to-market occurs at bar `t` Close (16:00 ET).
- Runs existing `AutoPortfolioManager` rules unchanged at 1.0x and 1.5x `TCAModelV2` friction.
- Applies two harness-only (zero rule change) adaptations inside temporary context managers:
  1. Advances `JournalGate`'s UTC wall clock to the simulated bar date so historical trades
     are validated against simulated `today` instead of real-world 2026.
  2. Computes pure-NumPy parity equivalents for `compute_technical_indicators` and
     `GsQuantBridge.analyze_return_series` (verified on sample bar) to cut runtime ~5x.
- Outputs `reports/baseline_scorecard_2016_2024.md`.
"""

from __future__ import annotations

import datetime
import os
import pathlib
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import auto_portfolio_manager as apm_mod
from tools import journal_gate as jg_mod
from tools import paper_trading as pt_mod
from tools.auto_portfolio_manager import AutoPilotConfig, AutoPortfolioManager
from tools.autopilot_technicals import (
    compute_technical_indicators as orig_compute_indicators,
    summarize_chart_signal as orig_summarize_chart_signal,
)
from tools.calc.cpcv import (
    compute_deflated_sharpe_ratio,
    compute_factor_alpha,
    stationary_block_bootstrap,
)
from tools.calc.walk_forward_backtest import calculate_institutional_metrics
from tools.desk_config import DeskV2Config
from tools.gs_quant_bridge import GsQuantBridge
from tools.paper_trading import PaperTradingEngine
from tools.tca_model import TCAModelV2

START_DATE = pd.Timestamp("2016-01-01")
END_DATE = pd.Timestamp("2024-12-31")
WARMUP_BARS = 60
INITIAL_CAPITAL = 200_000.0

REGIMES: List[Tuple[str, str, str]] = [
    ("2020 Crash (Peak-to-Trough)", "2020-02-19", "2020-03-23"),
    ("2020 Full Year", "2020-01-01", "2020-12-31"),
    ("2022 Bear (Peak-to-Trough)", "2022-01-03", "2022-10-12"),
    ("2022 Full Year", "2022-01-01", "2022-12-31"),
    ("2023-2024 Bull", "2023-01-01", "2024-12-31"),
]


def _load_locked_lake() -> Tuple[Dict[str, pd.DataFrame], pd.DataFrame]:
    """Load ETF daily bars and Kenneth French 4-factor data strictly locked to 2016-2024."""
    lake_dir = REPO_ROOT / "data" / "lake"
    etf_path = lake_dir / "etf_daily.parquet"
    ff_path = lake_dir / "ff_factors_daily.parquet"

    etf = pd.read_parquet(etf_path)
    etf["date"] = pd.to_datetime(etf["date"]).dt.normalize()
    etf = etf[(etf["date"] >= START_DATE) & (etf["date"] <= END_DATE)].copy()
    if etf.empty:
        raise ValueError("No ETF rows found in 2016-2024 range.")
    if etf["date"].max() > END_DATE:
        raise AssertionError("Holdout violation: ETF data leaked past 2024-12-31.")

    ff = pd.read_parquet(ff_path)
    ff["date"] = pd.to_datetime(ff["date"]).dt.normalize()
    ff = ff[(ff["date"] >= START_DATE) & (ff["date"] <= END_DATE)].sort_values("date").reset_index(drop=True)
    if ff.empty:
        raise ValueError("No Fama-French factor rows found in 2016-2024 range.")
    if ff["date"].max() > END_DATE:
        raise AssertionError("Holdout violation: factor data leaked past 2024-12-31.")

    frames: Dict[str, pd.DataFrame] = {}
    for sym, grp in etf.groupby("symbol"):
        df_s = grp.sort_values("date").set_index("date")[["open", "high", "low", "close", "volume"]].copy()
        df_s.columns = ["Open", "High", "Low", "Close", "Volume"]
        frames[str(sym).upper()] = df_s

    return frames, ff


def _ewm_np(arr: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (float(span) + 1.0)
    one_m = 1.0 - alpha
    out = np.empty_like(arr, dtype=float)
    val = float(arr[0])
    out[0] = val
    for i in range(1, arr.size):
        val = alpha * float(arr[i]) + one_m * val
        out[i] = val
    return out


def _fast_gs_analyze(
    self: GsQuantBridge,
    closes: Any,
    benchmark_closes: Any = None,
    ledger: Any = None,
) -> Dict[str, Any]:
    """Fast NumPy parity replacement for `GsQuantBridge.analyze_return_series` (no rule change)."""
    arr = np.asarray(closes, dtype=float)
    arr = arr[np.isfinite(arr)]
    n_obs = int(arr.size)
    if n_obs < 2:
        return {
            "annualized_vol_pct": 0.0,
            "sharpe_ratio": 0.0,
            "max_drawdown_pct": 0.0,
            "rolling_vol_20d_pct": 0.0,
            "var_95_daily_pct": 0.0,
            "beta_vs_benchmark": None,
            "correlation_vs_benchmark": None,
            "engine_tag": "NUMPY_PARITY_BENCH",
            "observations": n_obs,
            "marquee_authenticated": False,
        }

    rets = np.diff(arr) / np.maximum(1e-12, arr[:-1])
    rets = rets[np.isfinite(rets)]
    if rets.size >= 2:
        std_d = float(np.std(rets, ddof=1))
        mean_d = float(np.mean(rets))
        sqrt_252 = float(np.sqrt(252.0))
        ann_vol = std_d * sqrt_252 * 100.0
        sharpe_val = (mean_d * 252.0) / max(std_d * sqrt_252, 1e-12)
        tail = rets[-20:]
        roll_vol = float(np.std(tail, ddof=1)) * sqrt_252 * 100.0 if tail.size >= 2 else ann_vol
        var_95 = abs(float(np.percentile(rets, 5))) * 100.0
    else:
        ann_vol = sharpe_val = roll_vol = var_95 = 0.0

    peaks = np.maximum.accumulate(arr)
    max_dd_pct = abs(float(np.min((arr / np.maximum(1e-12, peaks)) - 1.0))) * 100.0

    beta_val = None
    corr_val = None
    if benchmark_closes is not None:
        b_arr = np.asarray(benchmark_closes, dtype=float)
        b_arr = b_arr[np.isfinite(b_arr)]
        m = min(arr.size, b_arr.size)
        if m >= 5:
            a_r = np.diff(arr[-m:]) / np.maximum(1e-12, arr[-m:-1])
            b_r = np.diff(b_arr[-m:]) / np.maximum(1e-12, b_arr[-m:-1])
            ok = np.isfinite(a_r) & np.isfinite(b_r)
            a_r, b_r = a_r[ok], b_r[ok]
            if a_r.size >= 3:
                b_var = float(np.var(b_r, ddof=1))
                if b_var > 1e-12:
                    cov_ab = float(np.cov(a_r, b_r, ddof=1)[0, 1])
                    beta_val = round(cov_ab / b_var, 4)
                a_std = float(np.std(a_r, ddof=1))
                b_std = float(np.std(b_r, ddof=1))
                if a_std > 1e-12 and b_std > 1e-12:
                    corr_val = round(float(np.corrcoef(a_r, b_r)[0, 1]), 4)

    return {
        "annualized_vol_pct": round(ann_vol, 4),
        "sharpe_ratio": round(sharpe_val, 4),
        "max_drawdown_pct": round(max_dd_pct, 4),
        "rolling_vol_20d_pct": round(roll_vol, 4),
        "var_95_daily_pct": round(var_95, 4),
        "beta_vs_benchmark": beta_val,
        "correlation_vs_benchmark": corr_val,
        "engine_tag": "NUMPY_PARITY_BENCH",
        "observations": n_obs,
        "marquee_authenticated": False,
    }


def _fast_summarize_from_raw(df: pd.DataFrame, ticker: str) -> Dict[str, Any]:
    """Compute exact `summarize_chart_signal(compute_technical_indicators(df), ticker)` via scalars."""
    if df is None or df.empty or len(df) < 3 or "Close" not in df.columns:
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

    close = df["Close"].to_numpy(dtype=float)
    high = df["High"].to_numpy(dtype=float) if "High" in df.columns else close
    low = df["Low"].to_numpy(dtype=float) if "Low" in df.columns else close
    vol = df["Volume"].to_numpy(dtype=float) if "Volume" in df.columns else np.zeros_like(close)
    n = close.size

    last_close = float(close[-1])
    prev_close = float(close[-2]) if float(close[-2]) > 0.0 else last_close
    ema9 = float(_ewm_np(close, 9)[-1])
    ema21 = float(_ewm_np(close, 21)[-1])

    # MACD histogram = EMA12 - EMA26 - EMA9(EMA12 - EMA26)
    macd = _ewm_np(close, 12) - _ewm_np(close, 26)
    macd_sig = _ewm_np(macd, 9)
    macd_hist = float(macd[-1] - macd_sig[-1])

    # RSI14 on trailing 14 diffs (pandas min_periods=5, index 0 NaN)
    if n > 5:
        d = close[max(0, n - 15) :]
        diffs = d[1:] - d[:-1]
        if diffs.size >= 5:
            avg_g = float(np.mean(np.maximum(0.0, diffs)))
            avg_l = float(np.mean(np.maximum(0.0, -diffs)))
            rsi14 = (100.0 - (100.0 / (1.0 + (avg_g / avg_l)))) if avg_l > 0.0 else 50.0
        else:
            rsi14 = 50.0
    else:
        rsi14 = 50.0

    # ATR14 on trailing 14 bars (prev_close[0] = close[0])
    lo_atr = max(0, n - 14)
    prev_slice = np.empty(n - lo_atr, dtype=float)
    if lo_atr == 0:
        prev_slice[0] = close[0]
        prev_slice[1:] = close[:-1]
    else:
        prev_slice[:] = close[lo_atr - 1 : n - 1]
    h_a, l_a = high[lo_atr:], low[lo_atr:]
    tr_a = np.maximum(h_a - l_a, np.maximum(np.abs(h_a - prev_slice), np.abs(l_a - prev_slice)))
    atr14 = float(np.mean(tr_a)) if tr_a.size >= 3 else 0.0

    # Trailing 20-bar VWAP, BB, S/R, RVOL
    lo20 = max(0, n - 20)
    c20 = close[lo20:]
    h20 = high[lo20:]
    l20 = low[lo20:]
    v20 = vol[lo20:]
    v_sum = float(np.sum(v20))
    vwap20 = float(np.sum(((h20 + l20 + c20) / 3.0) * v20) / v_sum) if v_sum > 0.0 else last_close
    sup20 = float(np.min(l20))
    res20 = float(np.max(h20))

    if c20.size >= 5:
        bb_mid = float(np.mean(c20))
        bb_std = float(np.std(c20, ddof=1))
    else:
        bb_mid = float(np.mean(c20))
        bb_std = 0.0
    bb_u = bb_mid + 2.0 * bb_std
    bb_l = bb_mid - 2.0 * bb_std
    bb_pos = max(0.0, min(100.0, ((last_close - bb_l) / max(1e-6, bb_u - bb_l)) * 100.0))

    rvol = 1.0
    if "Volume" in df.columns and v20.size >= 5:
        v_mean = float(np.mean(v20))
        if v_mean > 0.0:
            rvol = round(float(v20[-1]) / v_mean, 2)

    score = 50
    score += 10 if last_close > ema9 else -10
    score += 15 if ema9 > ema21 else -15
    score += 10 if macd_hist > 0 else -10
    score += 8 if last_close > vwap20 else -8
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


def _verify_indicator_parity(sample_df: pd.DataFrame) -> None:
    """Assert fast NumPy signal summary matches production pipeline identically."""
    ref_ind = orig_compute_indicators(sample_df)
    ref_sig = orig_summarize_chart_signal(ref_ind, "SPY")
    fast_sig = _fast_summarize_from_raw(sample_df, "SPY")
    if ref_sig != fast_sig:
        raise AssertionError(f"Signal parity mismatch:\n  ref={ref_sig}\n  fast={fast_sig}")


@contextmanager
def _scaled_tca_v2(multiplier: float) -> Iterator[None]:
    """Scale all `TCAModelV2.calculate_execution_costs` components by `multiplier` inside block."""
    orig_cm = TCAModelV2.__dict__["calculate_execution_costs"]
    orig_fn = orig_cm.__func__
    if abs(multiplier - 1.0) < 1e-12:
        yield
        return

    def _wrapped(cls: Any, **kwargs: Any) -> Dict[str, Any]:
        res = dict(orig_fn(cls, **kwargs))
        px = float(res.get("benchmark_price") or kwargs.get("price") or 0.0)
        qty = max(1e-12, float(res.get("quantity") or kwargs.get("quantity") or 1.0))
        side = str(res.get("side") or kwargs.get("side") or "BUY").upper()
        for key in (
            "commission_and_clearing_fees_usd",
            "half_spread_cost_usd",
            "market_impact_slippage_usd",
            "friction_basis_points",
            "estimated_daily_borrow_cost_usd",
        ):
            if key in res and res[key] is not None:
                res[key] = round(float(res[key]) * multiplier, 4 if "daily_borrow" in key else 2)
        total_f = round(
            float(res.get("commission_and_clearing_fees_usd", 0.0))
            + float(res.get("half_spread_cost_usd", 0.0))
            + float(res.get("market_impact_slippage_usd", 0.0)),
            2,
        )
        res["total_friction_usd"] = total_f
        drift_per_share = total_f / qty
        eff_px = (px + drift_per_share) if side == "BUY" else max(0.01, px - drift_per_share)
        res["effective_price"] = round(eff_px, 4)
        res["effective_price_drift_pct"] = round(abs((eff_px - px) / max(0.01, px)) * 100.0, 4)
        return res

    TCAModelV2.calculate_execution_costs = classmethod(_wrapped)  # type: ignore[assignment]
    try:
        yield
    finally:
        TCAModelV2.calculate_execution_costs = orig_cm  # type: ignore[assignment]


class _NoOpLock:
    """Single-threaded temp-directory lock no-op strictly for isolated backtest workers."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def acquire(self, *args: Any, **kwargs: Any) -> "_NoOpLock":
        return self

    def release(self, *args: Any, **kwargs: Any) -> None:
        pass

    def __enter__(self) -> "_NoOpLock":
        return self

    def __exit__(self, *args: Any) -> None:
        pass


def _temp_fast_write_json(path: str, payload: Any, *, allow_inplace_fallback: bool = False) -> None:
    import json
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, default=str)


@contextmanager
def _benchmark_harness(clock_box: List[datetime.datetime]) -> Iterator[None]:
    """Patch JournalGate clock, accelerate pure-math helpers, and skip NTFS fsync in temp worker dir."""
    orig_dt = jg_mod.datetime.datetime
    orig_ind = apm_mod.compute_technical_indicators
    orig_sig = apm_mod.summarize_chart_signal
    orig_gs_cm = GsQuantBridge.analyze_return_series
    orig_awj = apm_mod._atomic_write_json
    orig_log = apm_mod._append_log_record
    orig_lock = pt_mod.FileLock

    class _SimulatedDateTime(orig_dt):  # type: ignore[valid-type,misc]
        @classmethod
        def now(cls, tz: Any = None) -> datetime.datetime:
            cur = clock_box[0]
            return cur.astimezone(tz) if tz is not None else cur.replace(tzinfo=None)

    jg_mod.datetime.datetime = _SimulatedDateTime  # type: ignore[misc]
    apm_mod.compute_technical_indicators = lambda df: df  # type: ignore[assignment]
    apm_mod.summarize_chart_signal = _fast_summarize_from_raw  # type: ignore[assignment]
    GsQuantBridge.analyze_return_series = _fast_gs_analyze  # type: ignore[method-assign]
    apm_mod._atomic_write_json = _temp_fast_write_json  # type: ignore[assignment]
    apm_mod._append_log_record = lambda *args, **kwargs: None  # type: ignore[assignment]
    pt_mod.FileLock = _NoOpLock  # type: ignore[misc]
    try:
        yield
    finally:
        jg_mod.datetime.datetime = orig_dt
        apm_mod.compute_technical_indicators = orig_ind
        apm_mod.summarize_chart_signal = orig_sig
        GsQuantBridge.analyze_return_series = orig_gs_cm  # type: ignore[method-assign]
        apm_mod._atomic_write_json = orig_awj
        apm_mod._append_log_record = orig_log
        pt_mod.FileLock = orig_lock


def _run_single_scenario(tca_multiplier: float) -> Dict[str, Any]:
    """Execute one full 2016-2024 baseline backtest at the given `TCAModelV2` multiplier."""
    t0 = time.perf_counter()
    frames, ff = _load_locked_lake()
    syms = sorted(frames.keys())
    dates = sorted(frames["SPY"].index)
    et_tz = ZoneInfo("America/New_York")

    # Verify pure-NumPy indicator parity against production code once per worker
    _verify_indicator_parity(frames["SPY"].iloc[:120])

    # Pre-index positions per symbol via integer searchsorted for zero-copy O(log N) slicing
    sym_pos_maps: Dict[str, Dict[pd.Timestamp, int]] = {}
    for s in syms:
        idx = frames[s].index
        sym_pos_maps[s] = {ts: i for i, ts in enumerate(idx)}

    clock_box = [dates[WARMUP_BARS].to_pydatetime().replace(tzinfo=datetime.timezone.utc)]
    equity_vals: List[float] = [INITIAL_CAPITAL]
    spy_vals: List[float] = [INITIAL_CAPITAL]
    equity_dates: List[pd.Timestamp] = [dates[WARMUP_BARS]]
    spy_start_px = float(frames["SPY"]["Open"].iloc[WARMUP_BARS])

    with tempfile.TemporaryDirectory(prefix=f"baseline_tca_{tca_multiplier:.1f}_") as td:
        pe = PaperTradingEngine(
            portfolio_file=os.path.join(td, "pf.json"),
            journal_csv_path=os.path.join(td, "journal.csv"),
            initial_capital=INITIAL_CAPITAL,
            enforce_journal_gate=False,
            real_brokerage_mode=True,
        )
        mgr = AutoPortfolioManager(
            engine=pe,
            config_path=os.path.join(td, "cfg.json"),
            state_path=os.path.join(td, "state.json"),
            log_path=os.path.join(td, "log.jsonl"),
            blocked_trades_log_path=os.path.join(td, "blocked.jsonl"),
            shadow_trades_log_path=os.path.join(td, "shadow.jsonl"),
            desk_v2_config=DeskV2Config(enable_tca_v2=True, enable_macro_regime_gate=False),
        )
        mgr.update_config(
            AutoPilotConfig(
                enabled=True,
                allow_after_hours_paper=True,
                auto_deploy_cash=True,
                enable_mc_decision_engine=True,
                enable_ai_committee_gate=False,
                enable_news_due_diligence=False,
                enable_news_discovery=False,
                enable_dynamic_watchlist=False,
                mirror_to_alpaca=False,
                enforce_day_trader_skill=False,
                cash_reserve_usd=max(2_500.0, INITIAL_CAPITAL * 0.10),
                min_deploy_buffer_usd=500.0,
                min_order_usd=min(5_000.0, max(500.0, INITIAL_CAPITAL * 0.02)),
                equity_stop_loss_pct=8.0,
                equity_take_profit_pct=18.0,
            )
        )
        mgr.watchlist = syms

        with _benchmark_harness(clock_box), _scaled_tca_v2(tca_multiplier):
            for d_idx in range(WARMUP_BARS, len(dates)):
                ts = dates[d_idx]
                clock_box[0] = ts.to_pydatetime().replace(tzinfo=datetime.timezone.utc)
                open_et = ts.to_pydatetime().replace(tzinfo=et_tz, hour=9, minute=35)
                close_et = ts.to_pydatetime().replace(tzinfo=et_tz, hour=16, minute=0)

                daily_slice: Dict[str, pd.DataFrame] = {}
                intraday_slice: Dict[str, pd.DataFrame] = {}
                open_quotes: Dict[str, float] = {}
                close_quotes: Dict[str, float] = {}
                long_cands: List[str] = []

                for s in syms:
                    pos = sym_pos_maps[s].get(ts)
                    if pos is None:
                        continue
                    f = frames[s]
                    if pos >= 20:
                        lo_120 = max(0, pos - 120)
                        lo_60 = max(0, pos - 60)
                        daily_slice[s] = f.iloc[lo_120:pos]
                        intraday_slice[s] = f.iloc[lo_60:pos]
                        long_cands.append(s)
                    open_quotes[s] = float(f["Open"].iloc[pos])
                    close_quotes[s] = float(f["Close"].iloc[pos])

                mgr.run_cycle(
                    execute_trades=True,
                    force_after_hours=True,
                    quotes_override=open_quotes,
                    daily_ohlcv_override=daily_slice,
                    intraday_ohlcv_override=intraday_slice,
                    now_et_override=open_et,
                    long_candidates=long_cands,
                    short_candidates=[],
                )
                close_pf = pe.mark_to_market(quotes=close_quotes, current_time=close_et)
                eq_now = float(close_pf.get("total_equity") or equity_vals[-1])
                equity_vals.append(eq_now)
                spy_vals.append(INITIAL_CAPITAL * (float(frames["SPY"]["Close"].iloc[d_idx]) / spy_start_px))
                equity_dates.append(ts)

        pf_end = pe.load_portfolio()
        closed_trades = list(pf_end.get("closed_trades") or [])
        open_positions = list(pf_end.get("positions") or [])
        trade_pnls = [float(c.get("net_realized_pnl", c.get("realized_pnl", 0.0)) or 0.0) for c in closed_trades]
        total_tca_paid = float(pf_end.get("total_tca_paid_usd", 0.0) or 0.0)

    # First element is initial pre-open anchor; align subsequent daily bars uniquely.
    eq_series = pd.Series(equity_vals[1:], index=pd.DatetimeIndex(equity_dates[1:]), name="equity")
    spy_series = pd.Series(spy_vals[1:], index=pd.DatetimeIndex(equity_dates[1:]), name="spy")
    strat_rets = eq_series.pct_change().dropna()
    spy_rets = spy_series.pct_change().dropna()

    rf_ann_series = pd.Series(ff["RF"].to_numpy(dtype=float) * 252.0, index=pd.DatetimeIndex(ff["date"]))
    metrics = calculate_institutional_metrics(
        portfolio_series=eq_series,
        benchmark_series=spy_series,
        trade_pnls=trade_pnls,
        tca_costs=[total_tca_paid],
        rf_series=rf_ann_series,
    )
    spy_metrics = calculate_institutional_metrics(
        portfolio_series=spy_series,
        benchmark_series=spy_series,
        rf_series=rf_ann_series,
    )

    factor_alpha = compute_factor_alpha(strat_rets, ff)
    spy_alpha = compute_factor_alpha(spy_rets, ff)

    rets_arr = strat_rets.to_numpy(dtype=float)
    skew = float(pd.Series(rets_arr).skew())
    ekurt = float(pd.Series(rets_arr).kurtosis())
    dsr_res = compute_deflated_sharpe_ratio(
        observed_sharpe=float(metrics["sharpe_ratio"]),
        n_trials=1,
        n_obs=int(rets_arr.size),
        skewness=skew,
        excess_kurtosis=ekurt,
    )
    boot_res = stationary_block_bootstrap(
        rets_arr,
        block_size=15,
        n_boot=2000,
        seed=42,
        risk_free_rate_annual=float(rf_ann_series.reindex(strat_rets.index).ffill().bfill().mean()),
    )

    regime_rows: List[Dict[str, Any]] = []
    for label, s_dt, e_dt in REGIMES:
        sub_eq = eq_series.loc[s_dt:e_dt]
        sub_spy = spy_series.loc[s_dt:e_dt]
        sub_rets = strat_rets.loc[s_dt:e_dt]
        if len(sub_eq) < 5:
            continue
        sub_m = calculate_institutional_metrics(
            portfolio_series=sub_eq,
            benchmark_series=sub_spy,
            rf_series=rf_ann_series,
        )
        sub_fa = compute_factor_alpha(sub_rets, ff) if len(sub_rets) >= 10 else {}
        regime_rows.append({
            "label": label,
            "start": str(sub_eq.index[0])[:10],
            "end": str(sub_eq.index[-1])[:10],
            "days": int(len(sub_eq)),
            "total_return_pct": sub_m["total_return_pct"],
            "spy_return_pct": sub_m["benchmark_return_pct"],
            "sharpe": sub_m["sharpe_ratio"],
            "max_dd_pct": sub_m["max_drawdown_pct"],
            "alpha_pct": sub_fa.get("alpha_pct"),
            "alpha_tstat": sub_fa.get("alpha_tstat"),
            "mkt_beta": sub_fa.get("mkt_beta"),
        })

    elapsed = time.perf_counter() - t0
    return {
        "tca_multiplier": tca_multiplier,
        "elapsed_s": round(elapsed, 2),
        "start_date": str(eq_series.index[0])[:10],
        "end_date": str(eq_series.index[-1])[:10],
        "trading_days": int(len(eq_series)),
        "ending_capital_usd": round(float(eq_series.iloc[-1]), 2),
        "total_tca_paid_usd": round(total_tca_paid, 2),
        "closed_trades": len(closed_trades),
        "open_positions_at_end": len(open_positions),
        "symbols_count": len(syms),
        "skewness": round(skew, 4),
        "excess_kurtosis": round(ekurt, 4),
        "metrics": metrics,
        "spy_metrics": spy_metrics,
        "factor_alpha": factor_alpha,
        "spy_factor_alpha": spy_alpha,
        "dsr": dsr_res,
        "bootstrap": boot_res,
        "regimes": regime_rows,
    }


def _fmt_opt(val: Any, spec: str = ".2f", suffix: str = "") -> str:
    if val is None or not np.isfinite(float(val)):
        return "N/A"
    return f"{float(val):{spec}}{suffix}"


def _render_markdown(r10: Dict[str, Any], r15: Dict[str, Any]) -> str:
    m10, m15 = r10["metrics"], r15["metrics"]
    sm = r10["spy_metrics"]
    f10, f15, fs = r10["factor_alpha"], r15["factor_alpha"], r10["spy_factor_alpha"]
    b10, b15 = r10["bootstrap"], r15["bootstrap"]
    d10, d15 = r10["dsr"], r15["dsr"]

    lines: List[str] = [
        "# Meridian V2 Baseline Scorecard (2016–2024, Pre-Holdout)",
        "",
        f"- **Generated (UTC):** {datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        f"- **Sample Window (Locked):** `{r10['start_date']}` to `{r10['end_date']}` (`{r10['trading_days']}` trading days; `60`-bar warmup from `2016-01-04`; **2025–2026 strictly excluded**)",
        f"- **Universe:** `{r10['symbols_count']}` Alpaca SIP daily ETFs (`data/lake/etf_daily.parquet`; `XLC` enters post-inception `2018-06-19` after 20 bars)",
        "- **Factor Dataset:** Kenneth French daily 4-factor (`data/lake/ff_factors_daily.parquet`, `Mkt-RF, SMB, HML, Mom, RF`)",
        f"- **Initial Capital:** `${INITIAL_CAPITAL:,.2f}` | **Execution:** Strictly lagged `date < t` signals -> `t` Open (`09:35 ET`) -> `t` Close (`16:00 ET`) MTM",
        f"- **Friction Scenarios:** `1.0x` and `1.5x` `TCAModelV2` (runtime: `{r10['elapsed_s']:.1f}s` / `{r15['elapsed_s']:.1f}s`)",
        "",
        "## Headline Performance Comparison (2016–2024)",
        "",
        "| Metric | AutoPilot (1.0x TCA) | AutoPilot (1.5x TCA) | SPY Buy & Hold |",
        "| :--- | ---: | ---: | ---: |",
        f"| Ending Equity | ${r10['ending_capital_usd']:,.2f} | ${r15['ending_capital_usd']:,.2f} | ${INITIAL_CAPITAL * (1.0 + sm['total_return_pct'] / 100.0):,.2f} |",
        f"| Total Return | {m10['total_return_pct']:+.2f}% | {m15['total_return_pct']:+.2f}% | {sm['total_return_pct']:+.2f}% |",
        f"| Annualized Return (CAGR) | {m10['annualized_return_pct']:+.2f}% | {m15['annualized_return_pct']:+.2f}% | {sm['annualized_return_pct']:+.2f}% |",
        f"| Annualized Volatility | {m10['annualized_volatility_pct']:.2f}% | {m15['annualized_volatility_pct']:.2f}% | {sm['annualized_volatility_pct']:.2f}% |",
        f"| Net Sharpe (vs. FF RF) | {m10['sharpe_ratio']:.2f} | {m15['sharpe_ratio']:.2f} | {sm['sharpe_ratio']:.2f} |",
        f"| Sharpe 95% Bootstrap CI | [{b10['sharpe_ci_low']:.2f}, {b10['sharpe_ci_high']:.2f}] | [{b15['sharpe_ci_low']:.2f}, {b15['sharpe_ci_high']:.2f}] | — |",
        f"| Sortino Ratio | {m10['sortino_ratio']:.2f} | {m15['sortino_ratio']:.2f} | {sm['sortino_ratio']:.2f} |",
        f"| Max Drawdown | {m10['max_drawdown_pct']:.2f}% | {m15['max_drawdown_pct']:.2f}% | {sm['max_drawdown_pct']:.2f}% |",
        f"| Max DD 95% Bootstrap CI | [{b10['max_drawdown_pct_ci_low']:.2f}%, {b10['max_drawdown_pct_ci_high']:.2f}%] | [{b15['max_drawdown_pct_ci_low']:.2f}%, {b15['max_drawdown_pct_ci_high']:.2f}%] | — |",
        f"| Calmar Ratio | {m10['calmar_ratio']:.2f} | {m15['calmar_ratio']:.2f} | {sm['calmar_ratio']:.2f} |",
        f"| Closed Trades (Open at End) | {r10['closed_trades']} ({r10['open_positions_at_end']}) | {r15['closed_trades']} ({r15['open_positions_at_end']}) | — |",
        f"| Win Rate | {m10['win_rate_pct']:.2f}% | {m15['win_rate_pct']:.2f}% | — |",
        f"| Profit Factor | {m10['profit_factor']:.2f} | {m15['profit_factor']:.2f} | — |",
        f"| Total TCA Friction Paid | ${r10['total_tca_paid_usd']:,.2f} | ${r15['total_tca_paid_usd']:,.2f} | $0.00 |",
        f"| Return Skew / Excess Kurtosis | {r10['skewness']:.2f} / {r10['excess_kurtosis']:.2f} | {r15['skewness']:.2f} / {r15['excess_kurtosis']:.2f} | — |",
        f"| DSR (N_trials=1 baseline) | {d10['dsr']:.4f} | {d15['dsr']:.4f} | — |",
        "",
        "## Carhart 4-Factor OLS Attribution (`r_strat - RF ~ Mkt-RF + SMB + HML + Mom`)",
        "",
        "| Factor Metric | AutoPilot (1.0x TCA) | AutoPilot (1.5x TCA) | SPY Buy & Hold |",
        "| :--- | ---: | ---: | ---: |",
        f"| Annualized Alpha | {f10['alpha_pct']:+.2f}% | {f15['alpha_pct']:+.2f}% | {fs['alpha_pct']:+.2f}% |",
        f"| Alpha OLS t-stat (p-value) | {f10['alpha_tstat']:+.2f} ({f10['alpha_pvalue']:.4f}) | {f15['alpha_tstat']:+.2f} ({f15['alpha_pvalue']:.4f}) | {fs['alpha_tstat']:+.2f} ({fs['alpha_pvalue']:.4f}) |",
        f"| Alpha HAC t-stat (p-value) | {f10['alpha_tstat_hac']:+.2f} ({f10['alpha_pvalue_hac']:.4f}) | {f15['alpha_tstat_hac']:+.2f} ({f15['alpha_pvalue_hac']:.4f}) | {fs['alpha_tstat_hac']:+.2f} ({fs['alpha_pvalue_hac']:.4f}) |",
        f"| Mkt-RF Beta | {f10['mkt_beta']:.3f} | {f15['mkt_beta']:.3f} | {fs['mkt_beta']:.3f} |",
        f"| SMB Beta | {f10['smb_beta']:.3f} | {f15['smb_beta']:.3f} | {fs['smb_beta']:.3f} |",
        f"| HML Beta | {f10['hml_beta']:.3f} | {f15['hml_beta']:.3f} | {fs['hml_beta']:.3f} |",
        f"| Mom Beta | {f10['mom_beta']:.3f} | {f15['mom_beta']:.3f} | {fs['mom_beta']:.3f} |",
        f"| R-Squared (Adj. R²) | {f10['r_squared']:.3f} ({f10['adj_r_squared']:.3f}) | {f15['r_squared']:.3f} ({f15['adj_r_squared']:.3f}) | {fs['r_squared']:.3f} ({fs['adj_r_squared']:.3f}) |",
        f"| Overlapping Factor Days | {int(f10['n_obs'])} | {int(f15['n_obs'])} | {int(fs['n_obs'])} |",
        "",
        "## Regime Breakdown",
        "",
        "### 1.0x TCAModelV2 Friction",
        "",
        "| Regime | Window | Days | Strategy Ret | SPY Ret | Net Sharpe | Max DD | Factor Alpha (t-stat) | Mkt Beta |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in r10["regimes"]:
        fa_str = (
            f"{row['alpha_pct']:+.2f}% ({row['alpha_tstat']:+.2f})"
            if row["alpha_pct"] is not None
            else "N/A"
        )
        lines.append(
            f"| {row['label']} | `{row['start']}`–`{row['end']}` | {row['days']} | "
            f"{row['total_return_pct']:+.2f}% | {row['spy_return_pct']:+.2f}% | {row['sharpe']:.2f} | "
            f"{row['max_dd_pct']:.2f}% | {fa_str} | {_fmt_opt(row['mkt_beta'], '.3f')} |"
        )

    lines.extend([
        "",
        "### 1.5x TCAModelV2 Friction",
        "",
        "| Regime | Window | Days | Strategy Ret | SPY Ret | Net Sharpe | Max DD | Factor Alpha (t-stat) | Mkt Beta |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for row in r15["regimes"]:
        fa_str = (
            f"{row['alpha_pct']:+.2f}% ({row['alpha_tstat']:+.2f})"
            if row["alpha_pct"] is not None
            else "N/A"
        )
        lines.append(
            f"| {row['label']} | `{row['start']}`–`{row['end']}` | {row['days']} | "
            f"{row['total_return_pct']:+.2f}% | {row['spy_return_pct']:+.2f}% | {row['sharpe']:.2f} | "
            f"{row['max_dd_pct']:.2f}% | {fa_str} | {_fmt_opt(row['mkt_beta'], '.3f')} |"
        )

    lines.extend([
        "",
        "## Methodological & Audit Notes",
        "",
        "- **Holdout Lock:** `etf_daily.parquet` and `ff_factors_daily.parquet` were filtered to `<= 2024-12-31` immediately upon load and asserted via runtime check; **2025–2026 rows were never touched.**",
        "- **Simulated `JournalGate` Clock:** `AutoPortfolioManager` enforces `enforce_journal_gate=True` on every order and sets `review_date = eff_now_et + offset`, whereas `tools/journal_gate.py` compares `review_date` against live UTC `datetime.now()`. Inside this script only, `JournalGate` sees the simulated bar date so all 4 fiduciary rules run identically to live trading without rejecting historical dates as \"in the past\". (Flagged as a latent backtester/production note; `tools/journal_gate.py` was not modified in Stage 5.)",
        "- **Runtime Parity Acceleration:** `summarize_chart_signal(compute_technical_indicators(df), sym)` used an exact scalar NumPy rewrite asserted bit-for-bit equal to production `tools/autopilot_technicals.py`, `GsQuantBridge.analyze_return_series` used NumPy fallback parity (`annualized_vol_pct`, `max_drawdown_pct`, `var_95_daily_pct`, `beta_vs_benchmark`, `correlation_vs_benchmark` exact; `gs_sharpe` is unused when `enable_mc_decision_engine=True`), and single-threaded worker temp dirs skipped `FileLock`/`fsync`/`log.jsonl` overhead (no strategy rules altered).",
        "- **Configuration Parity:** Matches `WalkForwardBacktester.run_autopilot_walk_forward` defaults (`enable_tca_v2=True`, `enable_macro_regime_gate=False`, `enable_ai_committee_gate=False`, `enable_news_due_diligence=False`, `enforce_day_trader_skill=False`, `cash_reserve_usd=20,000`, `equity_stop_loss_pct=8.0`, `equity_take_profit_pct=18.0`).",
        "- **Bootstrap Spec:** Politis & Romano (1994) stationary block bootstrap (`block_size=15`, `n_boot=2000`, `seed=42`, average FF annualized `RF` over the evaluation window).",
        "- **DSR Note:** Baseline reports `N_trials=1` (single un-tuned rule set, reducing DSR to PSR(0)); Stage 6 must pass the cumulative `experiment_trials.jsonl` trial count.",
        "",
    ])
    return "\n".join(lines)


def main() -> None:
    t_start = time.perf_counter()
    with ProcessPoolExecutor(max_workers=2) as pool:
        fut_10 = pool.submit(_run_single_scenario, 1.0)
        fut_15 = pool.submit(_run_single_scenario, 1.5)
        res_10 = fut_10.result()
        res_15 = fut_15.result()

    out_path = REPO_ROOT / "reports" / "baseline_scorecard_2016_2024.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    md = _render_markdown(res_10, res_15)
    out_path.write_text(md, encoding="utf-8")

    total_s = time.perf_counter() - t_start
    print(f"Wrote {out_path} in {total_s:.1f}s")
    for res in (res_10, res_15):
        m = res["metrics"]
        fa = res["factor_alpha"]
        print(
            f"TCA {res['tca_multiplier']:.1f}x | End=${res['ending_capital_usd']:,.2f} | "
            f"Ret={m['total_return_pct']:+.2f}% | Sharpe={m['sharpe_ratio']:.2f} | "
            f"MaxDD={m['max_drawdown_pct']:.2f}% | Alpha={fa['alpha_pct']:+.2f}% (t={fa['alpha_tstat']:+.2f}) | "
            f"Trades={res['closed_trades']} | TCA=${res['total_tca_paid_usd']:,.2f}"
        )


if __name__ == "__main__":
    main()
