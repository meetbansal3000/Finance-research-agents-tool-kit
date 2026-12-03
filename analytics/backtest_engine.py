"""
analytics/backtest_engine.py - Deterministic Forward-Return & Benchmark Alpha Engine
Evaluates historical `signal_ledger` records cleanly against actual 7-day (5 trading days)
and 30-day (21 trading days) forward stock returns & benchmark alpha using `auto_adjust=True`
Close series, strict zero look-ahead `searchsorted` alignment, Pandas Spearman IC, and
Regime / Conviction Tier attribution buckets.
"""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Dict, List, Literal, Optional, Sequence, Tuple

import pandas as pd
import yfinance as yf
from pydantic import BaseModel, Field

from data.sentiment_ingest import DEFAULT_DB_PATH
from data.signal_ledger import SignalRecord, load_signals

try:
    import streamlit as st
    HAS_STREAMLIT = True
except ImportError:
    HAS_STREAMLIT = False


REGIME_ORDER = [
    "Smart-Money Accumulation",
    "Aligned Bullish",
    "Neutral / Mixed",
    "Aligned Bearish",
    "Crowded Retail Euphoria",
]


class SignalOutcome(BaseModel):
    """Per-signal forward-return & benchmark-alpha evaluation record."""

    signal_id: Optional[int] = None
    signal_date: str
    ticker: str
    is_demo: bool = False
    conviction_score: int
    stance: str
    retail_sentiment: float
    specialist_sentiment: float
    divergence_spread: float
    divergence_regime: str
    sentiment_velocity_7d: float = 0.0

    entry_date_aligned: Optional[str] = None
    entry_price: Optional[float] = None

    return_7d_pct: Optional[float] = None
    benchmark_7d_pct: Optional[float] = None
    alpha_7d_pct: Optional[float] = None

    return_30d_pct: Optional[float] = None
    benchmark_30d_pct: Optional[float] = None
    alpha_30d_pct: Optional[float] = None
    max_drawdown_30d_pct: Optional[float] = None

    status_7d: Literal["Matured", "Pending"] = "Pending"
    status_30d: Literal["Matured", "Pending"] = "Pending"


class RegimeStats(BaseModel):
    """Aggregated attribution performance across a divergence regime or conviction tier."""

    group_name: str
    signal_count: int = 0
    matured_count: int = 0
    mean_raw_return_pct: Optional[float] = None
    mean_alpha_pct: Optional[float] = None
    win_rate_pct: Optional[float] = None
    beat_benchmark_rate_pct: Optional[float] = None
    avg_max_drawdown_30d_pct: Optional[float] = None
    mean_alpha_7d_pct: Optional[float] = None
    mean_alpha_30d_pct: Optional[float] = None


class CohortCurvePoint(BaseModel):
    """Non-overlapping cumulative compounded cohort point vs. benchmark."""

    signal_date: str
    ticker: str
    trade_return_pct: float
    benchmark_return_pct: float
    cum_cohort_pct: float
    cum_benchmark_pct: float


class BacktestSummary(BaseModel):
    """Complete deterministic backtest & alpha attribution summary."""

    horizon_days: int = 21  # 5 = 7-Day (5 trading days), 21 = 30-Day (21 trading days)
    horizon_label: str = "30-Day (21 Trading Days)"
    benchmark_ticker: str = "SPY"
    total_signals: int = 0
    matured_count: int = 0
    pending_count: int = 0
    demo_signals_count: int = 0

    smart_money_avg_alpha_pct: Optional[float] = None
    high_conviction_beat_rate_pct: Optional[float] = None

    ic_conviction_7d: Optional[float] = None
    ic_conviction_30d: Optional[float] = None
    ic_spread_7d: Optional[float] = None
    ic_spread_30d: Optional[float] = None

    outcomes: List[SignalOutcome] = Field(default_factory=list)
    regime_stats: List[RegimeStats] = Field(default_factory=list)
    conviction_tier_stats: List[RegimeStats] = Field(default_factory=list)
    cohort_curve: List[CohortCurvePoint] = Field(default_factory=list)
    generated_at: str = Field(
        default_factory=lambda: datetime.datetime.now(datetime.timezone.utc).isoformat()
    )


def _extract_close_series(df: pd.DataFrame, symbols: Sequence[str]) -> Dict[str, pd.Series]:
    """
    Safely parse Close prices (auto_adjust=True -> always use 'Close', never 'Adj Close')
    handling both MultiIndex (group_by='ticker' or ('Close', ticker)) and flat single-ticker DataFrames.
    """
    out: Dict[str, pd.Series] = {}
    if df is None or df.empty:
        return out

    def _clean_series(s: pd.Series) -> pd.Series:
        clean = s.dropna().astype(float)
        idx = clean.index
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_localize(None)
        clean.index = idx.normalize()
        return clean[~clean.index.duplicated(keep="last")].sort_index()

    if isinstance(df.columns, pd.MultiIndex):
        lvl0 = set(df.columns.get_level_values(0))
        lvl1 = set(df.columns.get_level_values(1))
        for sym in symbols:
            try:
                if sym in lvl0 and "Close" in df[sym]:
                    out[sym] = _clean_series(df[sym]["Close"])
                elif "Close" in lvl0 and sym in lvl1:
                    out[sym] = _clean_series(df["Close"][sym])
            except Exception:
                continue
    else:
        if len(symbols) >= 1 and "Close" in df.columns:
            out[symbols[0]] = _clean_series(df["Close"])

    return out


def _download_price_matrix_uncached(
    symbols_tuple: Tuple[str, ...],
    start_str: str,
    end_str: str,
) -> Dict[str, pd.Series]:
    """Download auto-adjusted OHLCV daily Close series in one batched yfinance call."""
    if not symbols_tuple:
        return {}
    df = yf.download(
        list(symbols_tuple),
        start=start_str,
        end=end_str,
        auto_adjust=True,
        group_by="ticker",
        progress=False,
    )
    return _extract_close_series(df, symbols_tuple)


if HAS_STREAMLIT:
    @st.cache_data(ttl=3600, max_entries=50, show_spinner=False)
    def fetch_cached_close_series(
        symbols_tuple: Tuple[str, ...],
        start_str: str,
        end_str: str,
    ) -> Dict[str, pd.Series]:
        return _download_price_matrix_uncached(symbols_tuple, start_str, end_str)
else:
    def fetch_cached_close_series(
        symbols_tuple: Tuple[str, ...],
        start_str: str,
        end_str: str,
    ) -> Dict[str, pd.Series]:
        return _download_price_matrix_uncached(symbols_tuple, start_str, end_str)


def _compute_spearman_ic(scores: List[float], alphas: List[float]) -> Optional[float]:
    """Pure-Pandas Spearman rank IC when n >= 5."""
    if len(scores) < 5 or len(alphas) < 5 or len(scores) != len(alphas):
        return None
    s1 = pd.Series(scores, dtype=float)
    s2 = pd.Series(alphas, dtype=float)
    if s1.nunique() < 2 or s2.nunique() < 2:
        return None
    corr = s1.corr(s2, method="spearman")
    if pd.isna(corr):
        return None
    return round(float(corr), 3)


def _compute_group_stats(
    group_name: str,
    rows: List[SignalOutcome],
    horizon_days: int,
) -> RegimeStats:
    use_30 = horizon_days >= 21
    matured = [
        r
        for r in rows
        if (
            (r.status_30d == "Matured" and r.alpha_30d_pct is not None and r.return_30d_pct is not None)
            if use_30
            else (r.status_7d == "Matured" and r.alpha_7d_pct is not None and r.return_7d_pct is not None)
        )
    ]

    if not matured:
        return RegimeStats(group_name=group_name, signal_count=len(rows), matured_count=0)

    raw_vals = [float(r.return_30d_pct if use_30 else r.return_7d_pct) for r in matured]
    alpha_vals = [float(r.alpha_30d_pct if use_30 else r.alpha_7d_pct) for r in matured]
    dd_vals = [float(r.max_drawdown_30d_pct) for r in rows if r.max_drawdown_30d_pct is not None]

    a7_vals = [float(r.alpha_7d_pct) for r in rows if r.status_7d == "Matured" and r.alpha_7d_pct is not None]
    a30_vals = [float(r.alpha_30d_pct) for r in rows if r.status_30d == "Matured" and r.alpha_30d_pct is not None]

    n = len(matured)
    return RegimeStats(
        group_name=group_name,
        signal_count=len(rows),
        matured_count=n,
        mean_raw_return_pct=round(sum(raw_vals) / n, 2),
        mean_alpha_pct=round(sum(alpha_vals) / n, 2),
        win_rate_pct=round(sum(1 for v in raw_vals if v > 0) / n * 100.0, 1),
        beat_benchmark_rate_pct=round(sum(1 for v in alpha_vals if v > 0) / n * 100.0, 1),
        avg_max_drawdown_30d_pct=round(sum(dd_vals) / len(dd_vals), 2) if dd_vals else None,
        mean_alpha_7d_pct=round(sum(a7_vals) / len(a7_vals), 2) if a7_vals else None,
        mean_alpha_30d_pct=round(sum(a30_vals) / len(a30_vals), 2) if a30_vals else None,
    )


def evaluate_signals(
    signals: Sequence[SignalRecord],
    benchmark_ticker: str = "SPY",
    horizon_days: int = 21,
    price_map: Optional[Dict[str, pd.Series]] = None,
) -> BacktestSummary:
    """
    Evaluate a list of SignalRecords using strict zero-look-ahead forward return alignment.
    Supports injected `price_map` for deterministic offline unit tests, or downloads via yfinance cache.
    """
    bench_sym = (benchmark_ticker or "SPY").strip().upper()
    h_days = 21 if int(horizon_days) >= 21 else 5
    h_label = "30-Day (21 Trading Days)" if h_days == 21 else "7-Day (5 Trading Days)"

    if not signals:
        return BacktestSummary(horizon_days=h_days, horizon_label=h_label, benchmark_ticker=bench_sym)

    min_date_str = min(s.signal_date for s in signals)
    min_dt = datetime.date.fromisoformat(min_date_str) - datetime.timedelta(days=5)
    end_dt = datetime.date.today() + datetime.timedelta(days=1)

    if price_map is None:
        unique_syms = tuple(sorted({s.ticker.strip().upper() for s in signals} | {bench_sym}))
        price_map = fetch_cached_close_series(unique_syms, min_dt.isoformat(), end_dt.isoformat())

    bench_ser = price_map.get(bench_sym, pd.Series(dtype=float))
    outcomes: List[SignalOutcome] = []

    for sig in signals:
        sym = sig.ticker.strip().upper()
        stk_ser = price_map.get(sym, pd.Series(dtype=float))

        sig_ts = pd.Timestamp(sig.signal_date).normalize()
        entry_date_str: Optional[str] = None
        aligned_entry_px: Optional[float] = sig.entry_price

        r7, b7, a7 = None, None, None
        r30, b30, a30, mdd30 = None, None, None, None
        st7: Literal["Matured", "Pending"] = "Pending"
        st30: Literal["Matured", "Pending"] = "Pending"

        if not stk_ser.empty:
            idx_pos = int(stk_ser.index.searchsorted(sig_ts, side="left"))
            if idx_pos < len(stk_ser):
                entry_ts = stk_ser.index[idx_pos]
                entry_date_str = entry_ts.strftime("%Y-%m-%d")
                entry_px = float(stk_ser.iloc[idx_pos])
                aligned_entry_px = round(entry_px, 2) if entry_px > 0 else sig.entry_price

                if entry_px > 0:
                    # 7-Day = 5 trading days forward
                    idx_7 = idx_pos + 5
                    if idx_7 < len(stk_ser):
                        exit_px_7 = float(stk_ser.iloc[idx_7])
                        r7 = round(((exit_px_7 / entry_px) - 1.0) * 100.0, 2)
                        if not bench_ser.empty:
                            b_idx0 = int(bench_ser.index.searchsorted(entry_ts, side="left"))
                            b_idx7 = b_idx0 + 5
                            if b_idx0 < len(bench_ser) and b_idx7 < len(bench_ser):
                                b_px0 = float(bench_ser.iloc[b_idx0])
                                b_px7 = float(bench_ser.iloc[b_idx7])
                                if b_px0 > 0:
                                    b7 = round(((b_px7 / b_px0) - 1.0) * 100.0, 2)
                                    a7 = round(r7 - b7, 2)
                                    st7 = "Matured"
                        else:
                            st7 = "Matured"

                    # 30-Day = 21 trading days forward + worst intra-window drawdown
                    idx_30 = idx_pos + 21
                    if idx_30 < len(stk_ser):
                        exit_px_30 = float(stk_ser.iloc[idx_30])
                        r30 = round(((exit_px_30 / entry_px) - 1.0) * 100.0, 2)
                        win_ser = stk_ser.iloc[idx_pos : idx_30 + 1]
                        if not win_ser.empty:
                            run_max = win_ser.cummax()
                            dd_ser = ((win_ser / run_max) - 1.0) * 100.0
                            mdd30 = round(float(dd_ser.min()), 2)

                        if not bench_ser.empty:
                            b_idx0 = int(bench_ser.index.searchsorted(entry_ts, side="left"))
                            b_idx30 = b_idx0 + 21
                            if b_idx0 < len(bench_ser) and b_idx30 < len(bench_ser):
                                b_px0 = float(bench_ser.iloc[b_idx0])
                                b_px30 = float(bench_ser.iloc[b_idx30])
                                if b_px0 > 0:
                                    b30 = round(((b_px30 / b_px0) - 1.0) * 100.0, 2)
                                    a30 = round(r30 - b30, 2)
                                    st30 = "Matured"
                        else:
                            st30 = "Matured"

        outcomes.append(
            SignalOutcome(
                signal_id=sig.id,
                signal_date=sig.signal_date,
                ticker=sym,
                is_demo=sig.is_demo,
                conviction_score=sig.conviction_score,
                stance=sig.stance,
                retail_sentiment=sig.retail_sentiment,
                specialist_sentiment=sig.specialist_sentiment,
                divergence_spread=sig.divergence_spread,
                divergence_regime=sig.divergence_regime,
                sentiment_velocity_7d=sig.sentiment_velocity_7d,
                entry_date_aligned=entry_date_str,
                entry_price=aligned_entry_px,
                return_7d_pct=r7,
                benchmark_7d_pct=b7,
                alpha_7d_pct=a7,
                return_30d_pct=r30,
                benchmark_30d_pct=b30,
                alpha_30d_pct=a30,
                max_drawdown_30d_pct=mdd30,
                status_7d=st7,
                status_30d=st30,
            )
        )

    use_30 = h_days == 21
    matured_list = [o for o in outcomes if (o.status_30d == "Matured" if use_30 else o.status_7d == "Matured")]
    pending_count = len(outcomes) - len(matured_list)

    # Spearman Rank IC across matured sets
    matured_7 = [o for o in outcomes if o.status_7d == "Matured" and o.alpha_7d_pct is not None]
    matured_30 = [o for o in outcomes if o.status_30d == "Matured" and o.alpha_30d_pct is not None]

    ic_conv_7 = _compute_spearman_ic([o.conviction_score for o in matured_7], [float(o.alpha_7d_pct) for o in matured_7])
    ic_conv_30 = _compute_spearman_ic([o.conviction_score for o in matured_30], [float(o.alpha_30d_pct) for o in matured_30])
    ic_spr_7 = _compute_spearman_ic([o.divergence_spread for o in matured_7], [float(o.alpha_7d_pct) for o in matured_7])
    ic_spr_30 = _compute_spearman_ic([o.divergence_spread for o in matured_30], [float(o.alpha_30d_pct) for o in matured_30])

    # Regime Attribution
    all_regimes = list(dict.fromkeys(REGIME_ORDER + [o.divergence_regime for o in outcomes]))
    regime_stats = [
        _compute_group_stats(reg, [o for o in outcomes if o.divergence_regime == reg], h_days)
        for reg in all_regimes
    ]

    # Conviction Tier Attribution
    high_rows = [o for o in outcomes if o.conviction_score >= 70]
    mod_rows = [o for o in outcomes if 45 <= o.conviction_score <= 69]
    low_rows = [o for o in outcomes if o.conviction_score < 45]
    tier_stats = [
        _compute_group_stats("High Conviction (>= 70)", high_rows, h_days),
        _compute_group_stats("Moderate (45-69)", mod_rows, h_days),
        _compute_group_stats("Low / Avoid (< 45)", low_rows, h_days),
    ]

    sm_stat = next((r for r in regime_stats if r.group_name == "Smart-Money Accumulation"), None)
    hc_stat = tier_stats[0] if tier_stats else None

    # Equal-weight non-overlapping Cohort Curve for Smart-Money Accumulation + Conviction >= 70
    cohort_candidates = sorted(
        [
            o
            for o in matured_list
            if o.divergence_regime == "Smart-Money Accumulation" and o.conviction_score >= 70
        ],
        key=lambda x: x.signal_date,
    )
    cohort_curve: List[CohortCurvePoint] = []
    last_exit_by_ticker: Dict[str, datetime.date] = {}
    cum_port = 1.0
    cum_bench = 1.0
    cal_window_days = 30 if use_30 else 7

    for c in cohort_candidates:
        sig_dt = datetime.date.fromisoformat(c.entry_date_aligned or c.signal_date)
        if c.ticker in last_exit_by_ticker and sig_dt < last_exit_by_ticker[c.ticker]:
            continue  # Enforce non-overlapping holding period per security
        ret_t = float(c.return_30d_pct if use_30 else c.return_7d_pct)
        bench_t = float((c.benchmark_30d_pct if use_30 else c.benchmark_7d_pct) or 0.0)
        cum_port *= (1.0 + ret_t / 100.0)
        cum_bench *= (1.0 + bench_t / 100.0)
        last_exit_by_ticker[c.ticker] = sig_dt + datetime.timedelta(days=cal_window_days)
        cohort_curve.append(
            CohortCurvePoint(
                signal_date=c.signal_date,
                ticker=c.ticker,
                trade_return_pct=round(ret_t, 2),
                benchmark_return_pct=round(bench_t, 2),
                cum_cohort_pct=round((cum_port - 1.0) * 100.0, 2),
                cum_benchmark_pct=round((cum_bench - 1.0) * 100.0, 2),
            )
        )

    return BacktestSummary(
        horizon_days=h_days,
        horizon_label=h_label,
        benchmark_ticker=bench_sym,
        total_signals=len(outcomes),
        matured_count=len(matured_list),
        pending_count=pending_count,
        demo_signals_count=sum(1 for o in outcomes if o.is_demo),
        smart_money_avg_alpha_pct=sm_stat.mean_alpha_pct if sm_stat else None,
        high_conviction_beat_rate_pct=hc_stat.beat_benchmark_rate_pct if hc_stat else None,
        ic_conviction_7d=ic_conv_7,
        ic_conviction_30d=ic_conv_30,
        ic_spread_7d=ic_spr_7,
        ic_spread_30d=ic_spr_30,
        outcomes=outcomes,
        regime_stats=regime_stats,
        conviction_tier_stats=tier_stats,
        cohort_curve=cohort_curve,
    )


def run_signal_backtest(
    include_demo: bool = True,
    benchmark_ticker: str = "SPY",
    horizon_days: int = 21,
    regimes_filter: Optional[List[str]] = None,
    min_conviction: int = 0,
    db_path: Path = DEFAULT_DB_PATH,
) -> BacktestSummary:
    """Load persisted signals, filter cleanly, and evaluate forward alpha attribution."""
    records = load_signals(include_demo=include_demo, db_path=db_path)
    if regimes_filter is not None:
        allowed = set(regimes_filter)
        records = [r for r in records if r.divergence_regime in allowed]
    if min_conviction > 0:
        records = [r for r in records if r.conviction_score >= int(min_conviction)]
    return evaluate_signals(records, benchmark_ticker=benchmark_ticker, horizon_days=horizon_days)
