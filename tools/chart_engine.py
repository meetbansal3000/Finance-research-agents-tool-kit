"""
tools/chart_engine.py - Hybrid Chart Engine ("See & Predict")

Combines:
  1. Deterministic Programmatic Technical & Structure Analyzer:
     - EMAs (9, 21, 50, 200), intraday VWAP, ATR(14), RSI(14), MACD, Bollinger/Keltner squeeze
     - Swing highs/lows, clustered Support & Resistance zones (price band + touch count), trendlines
     - Chart & candlestick patterns (resistance breakout, support breakdown, EMA pullback,
       volatility squeeze, bullish/bearish engulfing, double top/bottom)
     - Market regime classification: TRENDING_UP, TRENDING_DOWN, RANGING, HIGH_VOL_EXPANSION
  2. Probabilistic Forecast Engine:
     - Multi-horizon cone (5, 10, 20 bars ahead) via drift-adjusted ATR + bootstrapped returns
     - Quantile bands (p10 <= p25 <= p50 <= p75 <= p90), directional probability, invalidation price
  3. Pure-Python Chart PNG Renderer (mplfinance/matplotlib Agg) + Vision-LLM Review:
     - Sends rendered PNG + compact JSON of programmatic levels through `tools/llm_router.py`
     - Merges programmatic + Vision-LLM output (or `quant_only_fallback`) into `ChartAnalysisResult`
     - Vision-LLM output can NEVER override data-freshness or paper-safety/risk rules.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import logging
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

import matplotlib
matplotlib.use("Agg")  # Headless pure-Python backend (Windows & Linux CI safe)
import matplotlib.pyplot as plt
import mplfinance as mpf
import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from tools.llm_router import LLMRouter, enforce_paper_safety_env, get_llm_router
from tools.market_data_feed import (
    NY_TZ,
    _normalize_ohlcv_df,
    check_bar_freshness,
    fetch_us_equity_bars,
    load_chart_desk_config,
    normalize_us_equity_ticker,
)

logger = logging.getLogger(__name__)

MarketRegime = Literal["TRENDING_UP", "TRENDING_DOWN", "RANGING", "HIGH_VOL_EXPANSION"]
BiasType = Literal["bullish", "bearish", "neutral"]


# ---------------------------------------------------------------------------
# Typed Output Models
# ---------------------------------------------------------------------------


class SwingPoint(BaseModel):
    kind: Literal["high", "low"]
    index: int
    timestamp: str
    price: float


class SupportResistanceZone(BaseModel):
    kind: Literal["support", "resistance"]
    low: float
    high: float
    mid: float
    touch_count: int
    strength: float
    last_touch_idx: int


class TrendlineInfo(BaseModel):
    kind: Literal["support_trendline", "resistance_trendline"]
    slope_per_bar: float
    intercept: float
    start_price: float
    end_price: float
    r_squared: float


class DetectedPattern(BaseModel):
    name: str
    direction: BiasType
    confidence: float = Field(ge=0.0, le=1.0)
    bar_index: int
    description: str


class ForecastHorizon(BaseModel):
    horizon_bars: int
    p10: float
    p25: float
    p50: float
    p75: float
    p90: float


class ProbabilisticForecast(BaseModel):
    current_price: float
    directional_probability_up: float = Field(ge=0.0, le=1.0)
    directional_probability_down: float = Field(ge=0.0, le=1.0)
    expected_drift_per_bar: float
    atr_14: float
    invalidation_price: float
    bias: BiasType
    horizons: List[ForecastHorizon]


class TechnicalSnapshot(BaseModel):
    close: float
    ema_9: float
    ema_21: float
    ema_50: float
    ema_200: float
    vwap: float
    atr_14: float
    atr_pct: float
    rsi_14: float
    macd: float
    macd_signal: float
    macd_hist: float
    bb_upper: float
    bb_mid: float
    bb_lower: float
    bb_width_pct: float
    kc_upper: float
    kc_lower: float
    squeeze_on: bool
    volume_ratio: float


class VisionReview(BaseModel):
    bias: BiasType = "neutral"
    confidence_0_to_100: float = Field(default=50.0, ge=0.0, le=100.0)
    confirmed_patterns: List[str] = Field(default_factory=list)
    key_support: Optional[float] = None
    key_resistance: Optional[float] = None
    invalidation_level: Optional[float] = None
    recommended_strategy: str = "wait_for_confirmation"
    rationale: str = ""
    provider_used: str = "quant_only_fallback"
    model_used: str = ""
    quant_only_fallback: bool = True
    raw_json_valid: bool = True


class ChartAnalysisResult(BaseModel):
    ticker: str
    interval: str
    bar_count: int
    as_of_utc: str
    regime: MarketRegime
    technicals: TechnicalSnapshot
    swing_highs: List[SwingPoint]
    swing_lows: List[SwingPoint]
    support_zones: List[SupportResistanceZone]
    resistance_zones: List[SupportResistanceZone]
    trendlines: List[TrendlineInfo]
    patterns: List[DetectedPattern]
    forecast: ProbabilisticForecast
    vision_review: VisionReview
    merged_bias: BiasType
    merged_confidence_0_to_100: float = Field(ge=0.0, le=100.0)
    key_support: Optional[float] = None
    key_resistance: Optional[float] = None
    invalidation_level: float
    recommended_strategy: str
    freshness: Dict[str, Any]
    risk_gate_passed: bool
    risk_gate_reason: str
    chart_png_path: Optional[str] = None
    trading_mode: str = "paper"
    live_trading_enabled: bool = False


# ---------------------------------------------------------------------------
# Deterministic Indicator & Structure Computation
# ---------------------------------------------------------------------------


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return default


def compute_indicators(df: pd.DataFrame, interval: str = "1h") -> pd.DataFrame:
    """
    Compute deterministic technical indicators on normalized OHLCV DataFrame:
      - EMA 9, 21, 50, 200
      - Intraday VWAP (reset per NY trading date for intraday intervals)
      - ATR(14), ATR%
      - RSI(14)
      - MACD(12, 26, 9)
      - Bollinger Bands(20, 2.0) & Keltner Channels(20, 1.5*ATR14) + Squeeze flag
    """
    norm = _normalize_ohlcv_df(df)
    if norm.empty:
        raise ValueError("Cannot compute indicators on empty OHLCV DataFrame.")

    out = norm.copy()
    close = out["Close"].astype(float)
    high = out["High"].astype(float)
    low = out["Low"].astype(float)
    vol = out["Volume"].astype(float).clip(lower=0.0)

    # EMAs
    for span in (9, 21, 50, 200):
        out[f"ema_{span}"] = close.ewm(span=span, adjust=False).mean()

    # Intraday VWAP
    tp = (high + low + close) / 3.0
    is_intraday = interval in ("1m", "5m", "15m", "30m", "1h", "4h")
    if is_intraday and isinstance(out.index, pd.DatetimeIndex):
        ny_dates = out.index.tz_convert(NY_TZ).date
        tp_vol = (tp * vol).groupby(ny_dates).cumsum()
        cum_vol = vol.groupby(ny_dates).cumsum()
    else:
        tp_vol = (tp * vol).cumsum()
        cum_vol = vol.cumsum()

    out["vwap"] = np.where(cum_vol > 0.0, tp_vol / cum_vol.replace(0.0, np.nan), close)
    out["vwap"] = pd.Series(out["vwap"], index=out.index).ffill().fillna(close)

    # True Range & ATR(14)
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["tr"] = tr
    out["atr_14"] = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean()
    out["atr_pct"] = (out["atr_14"] / close.replace(0.0, np.nan)).fillna(0.0) * 100.0

    # RSI(14)
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / 14.0, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    rsi = rsi.where(avg_loss > 0.0, np.where(avg_gain > 0.0, 100.0, 50.0))
    out["rsi_14"] = rsi.fillna(50.0)

    # MACD (12, 26, 9)
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    out["macd"] = ema12 - ema26
    out["macd_signal"] = out["macd"].ewm(span=9, adjust=False).mean()
    out["macd_hist"] = out["macd"] - out["macd_signal"]

    # Bollinger Bands (20, 2.0) & Keltner Channels (20, 1.5 * ATR14)
    bb_mid = close.rolling(window=20, min_periods=1).mean()
    bb_std = close.rolling(window=20, min_periods=1).std(ddof=0).fillna(0.0)
    out["bb_mid"] = bb_mid
    out["bb_upper"] = bb_mid + 2.0 * bb_std
    out["bb_lower"] = bb_mid - 2.0 * bb_std
    out["bb_width_pct"] = (
        (out["bb_upper"] - out["bb_lower"]) / bb_mid.replace(0.0, np.nan)
    ).fillna(0.0) * 100.0

    kc_mid = close.ewm(span=20, adjust=False).mean()
    out["kc_upper"] = kc_mid + 1.5 * out["atr_14"]
    out["kc_lower"] = kc_mid - 1.5 * out["atr_14"]
    out["squeeze_on"] = (out["bb_upper"] < out["kc_upper"]) & (
        out["bb_lower"] > out["kc_lower"]
    )

    vol_ma20 = vol.rolling(window=20, min_periods=1).mean()
    out["volume_ratio"] = np.where(vol_ma20 > 0.0, vol / vol_ma20, 1.0)
    return out


def detect_swing_points(
    ind_df: pd.DataFrame, left: int = 3, right: int = 3
) -> Tuple[List[SwingPoint], List[SwingPoint]]:
    """Detect local swing highs and swing lows."""
    n = len(ind_df)
    if n < 5:
        return [], []
    if n < left + right + 1:
        left = max(1, (n - 1) // 2)
        right = max(1, (n - 1) // 2)

    highs = ind_df["High"].to_numpy(dtype=float)
    lows = ind_df["Low"].to_numpy(dtype=float)
    idx_list = ind_df.index

    swing_highs: List[SwingPoint] = []
    swing_lows: List[SwingPoint] = []

    for i in range(left, n - right):
        win_h = highs[i - left : i + right + 1]
        win_l = lows[i - left : i + right + 1]
        ts = idx_list[i].isoformat()
        if highs[i] >= np.max(win_h) and np.sum(win_h == highs[i]) >= 1:
            if not swing_highs or (i - swing_highs[-1].index) >= 2:
                swing_highs.append(
                    SwingPoint(kind="high", index=i, timestamp=ts, price=round(float(highs[i]), 4))
                )
        if lows[i] <= np.min(win_l) and np.sum(win_l == lows[i]) >= 1:
            if not swing_lows or (i - swing_lows[-1].index) >= 2:
                swing_lows.append(
                    SwingPoint(kind="low", index=i, timestamp=ts, price=round(float(lows[i]), 4))
                )

    return swing_highs, swing_lows


def cluster_sr_zones(
    ind_df: pd.DataFrame,
    swing_highs: Sequence[SwingPoint],
    swing_lows: Sequence[SwingPoint],
    max_zones_per_side: int = 4,
) -> Tuple[List[SupportResistanceZone], List[SupportResistanceZone]]:
    """
    Cluster swing points into Support & Resistance zones with price band + touch count.
    """
    current_price = float(ind_df["Close"].iloc[-1])
    atr = max(float(ind_df["atr_14"].iloc[-1]), current_price * 0.005, 1e-4)
    band_tol = max(0.6 * atr, current_price * 0.008)

    highs_arr = ind_df["High"].to_numpy(dtype=float)
    lows_arr = ind_df["Low"].to_numpy(dtype=float)

    def _cluster(points: Sequence[SwingPoint]) -> List[Dict[str, Any]]:
        if not points:
            return []
        ordered = sorted(points, key=lambda p: p.price)
        clusters: List[List[SwingPoint]] = [[ordered[0]]]
        for pt in ordered[1:]:
            cluster_mid = float(np.mean([p.price for p in clusters[-1]]))
            if abs(pt.price - cluster_mid) <= band_tol:
                clusters[-1].append(pt)
            else:
                clusters.append([pt])

        results: List[Dict[str, Any]] = []
        for cl in clusters:
            prices = [p.price for p in cl]
            low_b = min(prices) - 0.15 * atr
            high_b = max(prices) + 0.15 * atr
            mid_b = float(np.mean(prices))
            # Count bar touches into the zone band
            bar_touches = int(
                np.sum((highs_arr >= low_b) & (lows_arr <= high_b))
            )
            touch_count = max(len(cl), min(bar_touches, len(cl) + 6))
            last_idx = max(p.index for p in cl)
            recency_bonus = 1.0 + (last_idx / max(len(ind_df), 1)) * 0.5
            strength = round(float(touch_count * recency_bonus), 3)
            results.append(
                {
                    "low": round(float(low_b), 4),
                    "high": round(float(high_b), 4),
                    "mid": round(float(mid_b), 4),
                    "touch_count": touch_count,
                    "strength": strength,
                    "last_touch_idx": last_idx,
                }
            )
        return results

    all_points = list(swing_lows) + list(swing_highs)
    clustered = _cluster(all_points)

    supports: List[SupportResistanceZone] = []
    resistances: List[SupportResistanceZone] = []
    for z in clustered:
        if z["mid"] <= current_price * 1.002:
            supports.append(SupportResistanceZone(kind="support", **z))
        else:
            resistances.append(SupportResistanceZone(kind="resistance", **z))

    supports.sort(key=lambda s: (-s.strength, abs(current_price - s.mid)))
    resistances.sort(key=lambda r: (-r.strength, abs(r.mid - current_price)))

    return supports[:max_zones_per_side], resistances[:max_zones_per_side]


def fit_recent_trendlines(
    ind_df: pd.DataFrame,
    swing_highs: Sequence[SwingPoint],
    swing_lows: Sequence[SwingPoint],
) -> List[TrendlineInfo]:
    """Fit linear regression trendlines on recent swing highs and swing lows."""
    trendlines: List[TrendlineInfo] = []
    n = len(ind_df)
    if n < 5:
        return trendlines

    def _fit(points: Sequence[SwingPoint], kind: Literal["support_trendline", "resistance_trendline"]) -> Optional[TrendlineInfo]:
        pts = list(points[-5:])
        if len(pts) < 2:
            return None
        xs = np.array([p.index for p in pts], dtype=float)
        ys = np.array([p.price for p in pts], dtype=float)
        if np.ptp(xs) == 0:
            return None
        slope, intercept = np.polyfit(xs, ys, 1)
        preds = slope * xs + intercept
        ss_res = float(np.sum((ys - preds) ** 2))
        ss_tot = float(np.sum((ys - np.mean(ys)) ** 2))
        r_sq = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-12 else 1.0
        r_sq = max(0.0, min(1.0, r_sq))
        return TrendlineInfo(
            kind=kind,
            slope_per_bar=round(float(slope), 6),
            intercept=round(float(intercept), 4),
            start_price=round(float(slope * xs[0] + intercept), 4),
            end_price=round(float(slope * (n - 1) + intercept), 4),
            r_squared=round(r_sq, 4),
        )

    sup_tl = _fit(swing_lows, "support_trendline")
    if sup_tl:
        trendlines.append(sup_tl)
    res_tl = _fit(swing_highs, "resistance_trendline")
    if res_tl:
        trendlines.append(res_tl)
    return trendlines


def detect_patterns(
    ind_df: pd.DataFrame,
    swing_highs: Sequence[SwingPoint],
    swing_lows: Sequence[SwingPoint],
    support_zones: Sequence[SupportResistanceZone],
    resistance_zones: Sequence[SupportResistanceZone],
) -> List[DetectedPattern]:
    """
    Detect deterministic chart & candlestick patterns:
      - resistance_breakout
      - support_breakdown
      - ema_pullback
      - volatility_squeeze
      - bullish_engulfing / bearish_engulfing
      - double_top / double_bottom
    """
    patterns: List[DetectedPattern] = []
    n = len(ind_df)
    if n < 3:
        return patterns

    last_idx = n - 1
    close = float(ind_df["Close"].iloc[-1])
    prev_close = float(ind_df["Close"].iloc[-2])
    low = float(ind_df["Low"].iloc[-1])
    high = float(ind_df["High"].iloc[-1])
    ema_9 = float(ind_df["ema_9"].iloc[-1])
    ema_21 = float(ind_df["ema_21"].iloc[-1])
    ema_50 = float(ind_df["ema_50"].iloc[-1])
    atr = max(float(ind_df["atr_14"].iloc[-1]), close * 0.005, 1e-4)
    vol_ratio = float(ind_df["volume_ratio"].iloc[-1])

    # 1. Resistance Breakout (prior swing high or resistance zone broken on latest bar)
    prior_res = [z for z in resistance_zones if z.last_touch_idx < last_idx - 1]
    prior_sh = [sh.price for sh in swing_highs if sh.index < last_idx - 1]
    res_level = (
        min(z.high for z in prior_res)
        if prior_res
        else (max(prior_sh[-3:]) if prior_sh else None)
    )
    if res_level is not None and prev_close <= res_level and close > res_level:
        conf = min(0.92, 0.65 + (0.15 if vol_ratio >= 1.2 else 0.05))
        patterns.append(
            DetectedPattern(
                name="resistance_breakout",
                direction="bullish",
                confidence=round(conf, 2),
                bar_index=last_idx,
                description=f"Close {close:.2f} broke above resistance {res_level:.2f} (vol {vol_ratio:.2f}x).",
            )
        )

    # 2. Support Breakdown
    prior_sup = [z for z in support_zones if z.last_touch_idx < last_idx - 1]
    prior_sl = [sl.price for sl in swing_lows if sl.index < last_idx - 1]
    sup_level = (
        max(z.low for z in prior_sup)
        if prior_sup
        else (min(prior_sl[-3:]) if prior_sl else None)
    )
    if sup_level is not None and prev_close >= sup_level and close < sup_level:
        conf = min(0.92, 0.65 + (0.15 if vol_ratio >= 1.2 else 0.05))
        patterns.append(
            DetectedPattern(
                name="support_breakdown",
                direction="bearish",
                confidence=round(conf, 2),
                bar_index=last_idx,
                description=f"Close {close:.2f} broke below support {sup_level:.2f} (vol {vol_ratio:.2f}x).",
            )
        )

    # 3. EMA Pullback (bullish or bearish)
    if ema_21 > ema_50 and close > ema_21 and low <= ema_21 + 0.5 * atr:
        patterns.append(
            DetectedPattern(
                name="ema_pullback",
                direction="bullish",
                confidence=0.68,
                bar_index=last_idx,
                description=f"Bullish pullback test of EMA21 ({ema_21:.2f}) within uptrend.",
            )
        )
    elif ema_21 < ema_50 and close < ema_21 and high >= ema_21 - 0.5 * atr:
        patterns.append(
            DetectedPattern(
                name="ema_pullback",
                direction="bearish",
                confidence=0.68,
                bar_index=last_idx,
                description=f"Bearish pullback rejection at EMA21 ({ema_21:.2f}) within downtrend.",
            )
        )

    # 4. Volatility Squeeze
    recent_sq = bool(ind_df["squeeze_on"].iloc[-3:].any())
    if recent_sq:
        patterns.append(
            DetectedPattern(
                name="volatility_squeeze",
                direction="neutral" if abs(ema_9 - ema_21) < 0.2 * atr else ("bullish" if ema_9 > ema_21 else "bearish"),
                confidence=0.72,
                bar_index=last_idx,
                description="Bollinger Bands inside Keltner Channels (volatility compression).",
            )
        )

    # 5. Bullish / Bearish Engulfing on last 2 bars
    o1 = float(ind_df["Open"].iloc[-2])
    c1 = float(ind_df["Close"].iloc[-2])
    o2 = float(ind_df["Open"].iloc[-1])
    c2 = float(ind_df["Close"].iloc[-1])
    if c1 < o1 and c2 > o2 and o2 <= c1 and c2 >= o1 and (c2 - o2) > (o1 - c1):
        patterns.append(
            DetectedPattern(
                name="bullish_engulfing",
                direction="bullish",
                confidence=0.70,
                bar_index=last_idx,
                description="Latest bullish candle engulfed prior bearish body.",
            )
        )
    elif c1 > o1 and c2 < o2 and o2 >= c1 and c2 <= o1 and (o2 - c2) > (c1 - o1):
        patterns.append(
            DetectedPattern(
                name="bearish_engulfing",
                direction="bearish",
                confidence=0.70,
                bar_index=last_idx,
                description="Latest bearish candle engulfed prior bullish body.",
            )
        )

    # 6. Double Top / Double Bottom
    if len(swing_highs) >= 2:
        p1, p2 = swing_highs[-2], swing_highs[-1]
        if (p2.index - p1.index) >= 5 and abs(p2.price - p1.price) <= max(0.8 * atr, 0.015 * p1.price):
            mid_low = float(ind_df["Low"].iloc[p1.index : p2.index + 1].min())
            if (max(p1.price, p2.price) - mid_low) >= 1.2 * atr:
                patterns.append(
                    DetectedPattern(
                        name="double_top",
                        direction="bearish",
                        confidence=0.71,
                        bar_index=p2.index,
                        description=f"Double top near {p1.price:.2f} / {p2.price:.2f} with neckline {mid_low:.2f}.",
                    )
                )

    if len(swing_lows) >= 2:
        t1, t2 = swing_lows[-2], swing_lows[-1]
        if (t2.index - t1.index) >= 5 and abs(t2.price - t1.price) <= max(0.8 * atr, 0.015 * t1.price):
            mid_high = float(ind_df["High"].iloc[t1.index : t2.index + 1].max())
            if (mid_high - min(t1.price, t2.price)) >= 1.2 * atr:
                patterns.append(
                    DetectedPattern(
                        name="double_bottom",
                        direction="bullish",
                        confidence=0.71,
                        bar_index=t2.index,
                        description=f"Double bottom near {t1.price:.2f} / {t2.price:.2f} with neckline {mid_high:.2f}.",
                    )
                )

    return patterns


def classify_market_regime(ind_df: pd.DataFrame) -> MarketRegime:
    """
    Classify market regime into:
      - HIGH_VOL_EXPANSION
      - TRENDING_UP
      - TRENDING_DOWN
      - RANGING
    """
    atr_pct_series = ind_df["atr_pct"]
    bb_w_series = ind_df["bb_width_pct"]
    med_atr_pct = max(float(atr_pct_series.median()), 1e-4)
    med_bb_w = max(float(bb_w_series.median()), 1e-4)

    curr_atr_pct = float(atr_pct_series.iloc[-1])
    curr_bb_w = float(bb_w_series.iloc[-1])

    if curr_atr_pct >= 2.2 * med_atr_pct or (
        curr_bb_w >= 2.0 * med_bb_w and curr_atr_pct >= 1.5 * med_atr_pct
    ):
        return "HIGH_VOL_EXPANSION"

    close = float(ind_df["Close"].iloc[-1])
    ema_9 = float(ind_df["ema_9"].iloc[-1])
    ema_21 = float(ind_df["ema_21"].iloc[-1])
    ema_50 = float(ind_df["ema_50"].iloc[-1])
    look = min(5, len(ind_df) - 1)
    ema21_slope = ema_21 - float(ind_df["ema_21"].iloc[-1 - look]) if look > 0 else 0.0

    if ema_9 > ema_21 > ema_50 and close > ema_21 and ema21_slope > 0:
        return "TRENDING_UP"
    if ema_9 < ema_21 < ema_50 and close < ema_21 and ema21_slope < 0:
        return "TRENDING_DOWN"
    return "RANGING"


# ---------------------------------------------------------------------------
# Probabilistic Forecast Engine
# ---------------------------------------------------------------------------


def build_probabilistic_forecast(
    ind_df: pd.DataFrame,
    regime: MarketRegime,
    support_zones: Sequence[SupportResistanceZone],
    resistance_zones: Sequence[SupportResistanceZone],
    patterns: Sequence[DetectedPattern],
    horizons: Sequence[int] = (5, 10, 20),
    n_bootstrap: int = 400,
    seed: int = 42,
) -> ProbabilisticForecast:
    """
    Generate multi-horizon probabilistic forecast cone (5, 10, 20 bars ahead)
    using drift-adjusted ATR + bootstrapped return volatility bands.
    """
    close = float(ind_df["Close"].iloc[-1])
    atr = max(float(ind_df["atr_14"].iloc[-1]), close * 0.003, 1e-4)
    rsi = float(ind_df["rsi_14"].iloc[-1])
    macd_hist = float(ind_df["macd_hist"].iloc[-1])
    ema_9 = float(ind_df["ema_9"].iloc[-1])
    ema_21 = float(ind_df["ema_21"].iloc[-1])
    ema_50 = float(ind_df["ema_50"].iloc[-1])

    # Directional probability score from structure + momentum + patterns
    score = 0.0
    if regime == "TRENDING_UP":
        score += 0.22
    elif regime == "TRENDING_DOWN":
        score -= 0.22
    if ema_9 > ema_21:
        score += 0.08
    else:
        score -= 0.08
    if ema_21 > ema_50:
        score += 0.08
    else:
        score -= 0.08
    if rsi > 55:
        score += 0.06
    elif rsi < 45:
        score -= 0.06
    if macd_hist > 0:
        score += 0.05
    elif macd_hist < 0:
        score -= 0.05
    for p in patterns:
        if p.direction == "bullish":
            score += 0.05 * p.confidence
        elif p.direction == "bearish":
            score -= 0.05 * p.confidence

    prob_up = max(0.08, min(0.92, 0.5 + score))
    prob_down = 1.0 - prob_up
    bias: BiasType = (
        "bullish" if prob_up >= 0.56 else ("bearish" if prob_up <= 0.44 else "neutral")
    )

    # Historical log returns for bootstrap
    closes = ind_df["Close"].astype(float)
    log_rets = np.log(closes / closes.shift(1)).dropna().to_numpy(dtype=float)
    if len(log_rets) < 5:
        log_rets = np.array([-atr / close, 0.0, atr / close], dtype=float)
    else:
        log_rets = log_rets[-min(60, len(log_rets)) :]

    # Drift-adjusted per-bar expectation blended with ATR scale
    hist_drift = float(np.mean(log_rets))
    directional_drift = (prob_up - 0.5) * (atr / max(close, 1e-4)) * 0.35
    drift_per_bar = 0.4 * hist_drift + 0.6 * directional_drift
    atr_sigma = atr / max(close, 1e-4)
    hist_sigma = max(float(np.std(log_rets)), 1e-4)
    blended_sigma = 0.5 * atr_sigma + 0.5 * hist_sigma

    rng = np.random.default_rng(seed)
    centered_rets = log_rets - float(np.mean(log_rets))
    if np.std(centered_rets) > 1e-8:
        scaled_rets = centered_rets * (blended_sigma / float(np.std(centered_rets)))
    else:
        scaled_rets = np.array([-blended_sigma, 0.0, blended_sigma], dtype=float)

    horizon_models: List[ForecastHorizon] = []
    for h in horizons:
        h_int = max(1, int(h))
        sampled = rng.choice(scaled_rets, size=(n_bootstrap, h_int), replace=True)
        cum_log = np.sum(sampled + drift_per_bar, axis=1)
        sim_prices = np.maximum(0.01, close * np.exp(cum_log))
        q10, q25, q50, q75, q90 = np.quantile(sim_prices, [0.10, 0.25, 0.50, 0.75, 0.90])
        ordered = sorted([float(q10), float(q25), float(q50), float(q75), float(q90)])
        horizon_models.append(
            ForecastHorizon(
                horizon_bars=h_int,
                p10=round(ordered[0], 4),
                p25=round(ordered[1], 4),
                p50=round(ordered[2], 4),
                p75=round(ordered[3], 4),
                p90=round(ordered[4], 4),
            )
        )

    # Structural invalidation price
    if bias == "bullish":
        if support_zones:
            invalidation = min(support_zones[0].low, close - 1.2 * atr)
        else:
            invalidation = close - 1.5 * atr
    elif bias == "bearish":
        if resistance_zones:
            invalidation = max(resistance_zones[0].high, close + 1.2 * atr)
        else:
            invalidation = close + 1.5 * atr
    else:
        invalidation = close - 1.5 * atr

    invalidation = max(0.01, round(float(invalidation), 4))

    return ProbabilisticForecast(
        current_price=round(close, 4),
        directional_probability_up=round(prob_up, 4),
        directional_probability_down=round(prob_down, 4),
        expected_drift_per_bar=round(float(drift_per_bar * close), 6),
        atr_14=round(atr, 4),
        invalidation_price=invalidation,
        bias=bias,
        horizons=horizon_models,
    )


# ---------------------------------------------------------------------------
# Pure-Python Chart PNG Renderer (mplfinance / matplotlib Agg)
# ---------------------------------------------------------------------------


def render_chart_png(
    ind_df: pd.DataFrame,
    ticker: str,
    interval: str,
    support_zones: Sequence[SupportResistanceZone],
    resistance_zones: Sequence[SupportResistanceZone],
    patterns: Sequence[DetectedPattern],
    output_path: Optional[Path] = None,
    max_bars: int = 120,
) -> bytes:
    """
    Render a high-contrast annotated candlestick PNG (price, EMAs, volume, S/R zones,
    and pattern markers) using mplfinance/matplotlib in pure Python (no browser).
    """
    plot_df = ind_df.tail(max_bars).copy()
    if plot_df.empty:
        raise ValueError("Cannot render chart for empty DataFrame.")

    # Ensure index is tz-naive DatetimeIndex for mplfinance cleanly
    if isinstance(plot_df.index, pd.DatetimeIndex) and plot_df.index.tzinfo is not None:
        plot_df.index = plot_df.index.tz_convert(NY_TZ).tz_localize(None)

    addplots = []
    for col, color, width in (
        ("ema_9", "#38bdf8", 1.1),
        ("ema_21", "#facc15", 1.2),
        ("ema_50", "#c084fc", 1.3),
    ):
        if col in plot_df.columns and plot_df[col].notna().any():
            addplots.append(
                mpf.make_addplot(plot_df[col], color=color, width=width)
            )
    if "ema_200" in plot_df.columns and len(plot_df) >= 60:
        addplots.append(
            mpf.make_addplot(plot_df["ema_200"], color="#f97316", width=1.1, linestyle="--")
        )

    mc = mpf.make_marketcolors(
        up="#22c55e",
        down="#ef4444",
        edge="inherit",
        wick="inherit",
        volume={"up": "#22c55e", "down": "#ef4444"},
    )
    style = mpf.make_mpf_style(
        base_mpf_style="nightclouds",
        marketcolors=mc,
        facecolor="#0f172a",
        figcolor="#0f172a",
        gridcolor="#1e293b",
        gridstyle="--",
        rc={"axes.labelcolor": "#e2e8f0", "xtick.color": "#94a3b8", "ytick.color": "#94a3b8"},
    )

    has_vol = bool((plot_df["Volume"] > 0).any())
    kwargs: Dict[str, Any] = {
        "type": "candle",
        "style": style,
        "volume": has_vol,
        "title": f"{ticker} ({interval}) - Price, EMAs & Structure",
        "figsize": (12, 7),
        "returnfig": True,
        "warn_too_much_data": 500,
    }
    if addplots:
        kwargs["addplot"] = addplots

    fig, axes = mpf.plot(plot_df[["Open", "High", "Low", "Close", "Volume"]], **kwargs)
    ax_main = axes[0]

    # Annotate Support & Resistance zones
    for z in support_zones[:3]:
        ax_main.axhspan(z.low, z.high, color="#22c55e", alpha=0.14)
        ax_main.axhline(z.mid, color="#22c55e", linestyle=":", linewidth=0.9, alpha=0.8)
    for z in resistance_zones[:3]:
        ax_main.axhspan(z.low, z.high, color="#ef4444", alpha=0.14)
        ax_main.axhline(z.mid, color="#ef4444", linestyle=":", linewidth=0.9, alpha=0.8)

    # Annotate pattern markers on the last bar / pattern bar
    offset_base = len(ind_df) - len(plot_df)
    for idx_p, pat in enumerate(patterns[:4]):
        rel_x = max(0, min(len(plot_df) - 1, pat.bar_index - offset_base))
        y_val = float(plot_df["High"].iloc[rel_x])
        marker_color = (
            "#22c55e" if pat.direction == "bullish" else ("#ef4444" if pat.direction == "bearish" else "#38bdf8")
        )
        ax_main.annotate(
            pat.name,
            xy=(rel_x, y_val),
            xytext=(max(0, rel_x - 8), y_val * (1.004 + 0.003 * idx_p)),
            color=marker_color,
            fontsize=8,
            fontweight="bold",
            arrowprops={"arrowstyle": "->", "color": marker_color, "lw": 0.8},
        )

    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=130, bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)
    png_bytes = buf.getvalue()

    if output_path is not None:
        raw_out = os.fspath(output_path)
        if "\x00" in raw_out:
            raise ValueError("Unsafe chart output path")
        resolved_out = os.path.normpath(os.path.realpath(raw_out))
        project_root = os.path.normpath(os.path.realpath(os.path.join(os.path.dirname(__file__), "..")))
        snapshots_root = os.path.normpath(os.path.realpath(os.path.join(project_root, "data", "chart_snapshots")))
        reports_root = os.path.normpath(os.path.realpath(os.path.join(project_root, "reports")))
        temp_root = os.path.normpath(os.path.realpath(tempfile.gettempdir()))

        if resolved_out.startswith(snapshots_root + os.sep):
            safe_out = resolved_out
        elif resolved_out.startswith(reports_root + os.sep):
            safe_out = resolved_out
        elif resolved_out.startswith(temp_root + os.sep):
            safe_out = resolved_out
        else:
            raise ValueError(f"Unsafe chart output path: {output_path!r}")

        os.makedirs(os.path.dirname(safe_out), exist_ok=True)
        with open(safe_out, "wb") as fh:
            fh.write(png_bytes)

    return png_bytes


# ---------------------------------------------------------------------------
# Vision-LLM Prompting & Strict JSON Parsing
# ---------------------------------------------------------------------------


def _extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    """Extract a JSON object from raw LLM output (stripping markdown fences if present)."""
    text = (raw_text or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()
    else:
        brace_match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if brace_match:
            text = brace_match.group(0).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _build_quant_fallback_vision_review(
    forecast: ProbabilisticForecast,
    patterns: Sequence[DetectedPattern],
    support_zones: Sequence[SupportResistanceZone],
    resistance_zones: Sequence[SupportResistanceZone],
    regime: MarketRegime,
) -> VisionReview:
    strat = (
        "trend_pullback_long"
        if forecast.bias == "bullish" and regime == "TRENDING_UP"
        else (
            "trend_rally_short"
            if forecast.bias == "bearish" and regime == "TRENDING_DOWN"
            else "range_or_breakout_wait"
        )
    )
    conf = round(abs(forecast.directional_probability_up - 0.5) * 200.0, 1)
    conf = max(35.0, min(85.0, conf + 30.0))
    return VisionReview(
        bias=forecast.bias,
        confidence_0_to_100=conf,
        confirmed_patterns=[p.name for p in patterns],
        key_support=support_zones[0].mid if support_zones else None,
        key_resistance=resistance_zones[0].mid if resistance_zones else None,
        invalidation_level=forecast.invalidation_price,
        recommended_strategy=strat,
        rationale="Deterministic quant-only fallback (Vision-LLM unavailable or skipped).",
        provider_used="quant_only_fallback",
        model_used="deterministic_quant",
        quant_only_fallback=True,
        raw_json_valid=True,
    )


def request_vision_review(
    png_bytes: bytes,
    compact_levels: Dict[str, Any],
    forecast: ProbabilisticForecast,
    patterns: Sequence[DetectedPattern],
    support_zones: Sequence[SupportResistanceZone],
    resistance_zones: Sequence[SupportResistanceZone],
    regime: MarketRegime,
    *,
    llm_router: Optional[LLMRouter] = None,
    provider_priority: Optional[Sequence[str]] = None,
) -> VisionReview:
    """
    Send rendered PNG + compact JSON of programmatic levels through `tools/llm_router.py`.
    Falls back cleanly to `quant_only_fallback` on provider exhaustion or invalid JSON.
    """
    router = llm_router or get_llm_router()
    system_prompt = (
        "You are an institutional technical chart analyst. Inspect the annotated candlestick chart "
        "and programmatic structure JSON. Respond ONLY with a single valid JSON object containing keys: "
        "bias ('bullish'|'bearish'|'neutral'), confidence_0_to_100 (number 0..100), "
        "confirmed_patterns (array of strings), key_support (number|null), "
        "key_resistance (number|null), invalidation_level (number|null), "
        "recommended_strategy (string), rationale (string), provider_used (string)."
    )
    user_prompt = (
        "Analyze this chart and reconcile with the programmatic levels:\n"
        + json.dumps(compact_levels, separators=(",", ":"))
    )

    resp = router.generate_vision(
        prompt=user_prompt,
        image_bytes=png_bytes,
        image_mime_type="image/png",
        system_prompt=system_prompt,
        temperature=0.1,
        max_tokens=700,
        provider_priority=provider_priority,
    )

    if not resp.get("ok") or resp.get("quant_only_fallback"):
        return _build_quant_fallback_vision_review(
            forecast, patterns, support_zones, resistance_zones, regime
        )

    parsed = _extract_json_object(str(resp.get("content") or ""))
    if not parsed:
        fb = _build_quant_fallback_vision_review(
            forecast, patterns, support_zones, resistance_zones, regime
        )
        fb.raw_json_valid = False
        fb.rationale = (
            f"Vision provider '{resp.get('provider')}' returned non-JSON output; "
            "reverted to deterministic quant_only_fallback."
        )
        return fb

    raw_bias = str(parsed.get("bias") or forecast.bias).strip().lower()
    bias: BiasType = raw_bias if raw_bias in ("bullish", "bearish", "neutral") else forecast.bias
    conf = max(0.0, min(100.0, _safe_float(parsed.get("confidence_0_to_100"), 50.0)))
    confirmed = parsed.get("confirmed_patterns")
    if not isinstance(confirmed, list):
        confirmed = [p.name for p in patterns]
    confirmed_strs = [str(x) for x in confirmed if str(x).strip()]

    return VisionReview(
        bias=bias,
        confidence_0_to_100=round(conf, 2),
        confirmed_patterns=confirmed_strs,
        key_support=(
            _safe_float(parsed.get("key_support"))
            if parsed.get("key_support") is not None
            else (support_zones[0].mid if support_zones else None)
        ),
        key_resistance=(
            _safe_float(parsed.get("key_resistance"))
            if parsed.get("key_resistance") is not None
            else (resistance_zones[0].mid if resistance_zones else None)
        ),
        invalidation_level=(
            _safe_float(parsed.get("invalidation_level"))
            if parsed.get("invalidation_level") is not None
            else forecast.invalidation_price
        ),
        recommended_strategy=str(parsed.get("recommended_strategy") or "wait_for_confirmation"),
        rationale=str(parsed.get("rationale") or "")[:600],
        provider_used=str(parsed.get("provider_used") or resp.get("provider") or "unknown"),
        model_used=str(resp.get("model") or ""),
        quant_only_fallback=False,
        raw_json_valid=True,
    )


# ---------------------------------------------------------------------------
# High-Level Orchestrator: Analyze DataFrame or Fetch + Analyze Ticker
# ---------------------------------------------------------------------------


def analyze_chart_dataframe(
    df: pd.DataFrame,
    ticker: str,
    interval: str = "1h",
    *,
    freshness: Optional[Dict[str, Any]] = None,
    now_utc: Optional[dt.datetime] = None,
    max_age_seconds: int = 180,
    enable_vision: bool = True,
    llm_router: Optional[LLMRouter] = None,
    provider_priority: Optional[Sequence[str]] = None,
    chart_output_path: Optional[Path] = None,
) -> ChartAnalysisResult:
    """
    Run the full Hybrid Chart Engine on an OHLCV DataFrame:
      1. Deterministic technicals, S/R zones, trendlines, patterns, regime
      2. Probabilistic forecast cone (5, 10, 20 bars)
      3. Pure-Python PNG rendering + optional Vision-LLM review via `tools/llm_router.py`
      4. Merge while enforcing freshness & paper-only risk rules.
    """
    safety = enforce_paper_safety_env()
    ind_df = compute_indicators(df, interval=interval)

    freshness_info = (
        freshness
        if freshness is not None
        else check_bar_freshness(
            ind_df, interval=interval, now_utc=now_utc, max_age_seconds=max_age_seconds
        )
    )
    risk_gate_passed = bool(freshness_info.get("ok", False))
    risk_gate_reason = (
        "Data freshness & paper safety checks passed."
        if risk_gate_passed
        else str(freshness_info.get("reason") or "STALE_DATA: Failed freshness gate.")
    )

    swing_highs, swing_lows = detect_swing_points(ind_df)
    support_zones, resistance_zones = cluster_sr_zones(ind_df, swing_highs, swing_lows)
    trendlines = fit_recent_trendlines(ind_df, swing_highs, swing_lows)
    patterns = detect_patterns(
        ind_df, swing_highs, swing_lows, support_zones, resistance_zones
    )
    regime = classify_market_regime(ind_df)
    forecast = build_probabilistic_forecast(
        ind_df, regime, support_zones, resistance_zones, patterns
    )

    last = ind_df.iloc[-1]
    technicals = TechnicalSnapshot(
        close=round(float(last["Close"]), 4),
        ema_9=round(float(last["ema_9"]), 4),
        ema_21=round(float(last["ema_21"]), 4),
        ema_50=round(float(last["ema_50"]), 4),
        ema_200=round(float(last["ema_200"]), 4),
        vwap=round(float(last["vwap"]), 4),
        atr_14=round(float(last["atr_14"]), 4),
        atr_pct=round(float(last["atr_pct"]), 4),
        rsi_14=round(float(last["rsi_14"]), 2),
        macd=round(float(last["macd"]), 4),
        macd_signal=round(float(last["macd_signal"]), 4),
        macd_hist=round(float(last["macd_hist"]), 4),
        bb_upper=round(float(last["bb_upper"]), 4),
        bb_mid=round(float(last["bb_mid"]), 4),
        bb_lower=round(float(last["bb_lower"]), 4),
        bb_width_pct=round(float(last["bb_width_pct"]), 4),
        kc_upper=round(float(last["kc_upper"]), 4),
        kc_lower=round(float(last["kc_lower"]), 4),
        squeeze_on=bool(last["squeeze_on"]),
        volume_ratio=round(float(last["volume_ratio"]), 3),
    )

    png_bytes = render_chart_png(
        ind_df=ind_df,
        ticker=ticker,
        interval=interval,
        support_zones=support_zones,
        resistance_zones=resistance_zones,
        patterns=patterns,
        output_path=chart_output_path,
    )

    compact_levels = {
        "ticker": ticker,
        "interval": interval,
        "close": technicals.close,
        "regime": regime,
        "ema_9": technicals.ema_9,
        "ema_21": technicals.ema_21,
        "ema_50": technicals.ema_50,
        "vwap": technicals.vwap,
        "atr_14": technicals.atr_14,
        "rsi_14": technicals.rsi_14,
        "squeeze_on": technicals.squeeze_on,
        "support_zones": [{"mid": s.mid, "touches": s.touch_count} for s in support_zones[:3]],
        "resistance_zones": [{"mid": r.mid, "touches": r.touch_count} for r in resistance_zones[:3]],
        "patterns": [p.name for p in patterns],
        "quant_bias": forecast.bias,
        "quant_prob_up": forecast.directional_probability_up,
        "quant_invalidation": forecast.invalidation_price,
    }

    if enable_vision:
        vision_review = request_vision_review(
            png_bytes=png_bytes,
            compact_levels=compact_levels,
            forecast=forecast,
            patterns=patterns,
            support_zones=support_zones,
            resistance_zones=resistance_zones,
            regime=regime,
            llm_router=llm_router,
            provider_priority=provider_priority,
        )
    else:
        vision_review = _build_quant_fallback_vision_review(
            forecast, patterns, support_zones, resistance_zones, regime
        )

    # Merge programmatic + Vision-LLM (Vision-LLM NEVER overrides freshness or risk rules)
    quant_conf = round(max(30.0, min(90.0, abs(forecast.directional_probability_up - 0.5) * 180.0 + 35.0)), 2)
    if vision_review.quant_only_fallback:
        merged_bias: BiasType = forecast.bias
        merged_conf = quant_conf
    else:
        if vision_review.bias == forecast.bias:
            merged_bias = forecast.bias
            merged_conf = round(0.55 * quant_conf + 0.45 * vision_review.confidence_0_to_100, 2)
        elif forecast.bias == "neutral":
            merged_bias = vision_review.bias
            merged_conf = round(0.5 * quant_conf + 0.5 * vision_review.confidence_0_to_100 * 0.85, 2)
        else:
            # Disagreement between quant and Vision-LLM -> dampen confidence
            merged_bias = forecast.bias
            merged_conf = round(min(quant_conf, vision_review.confidence_0_to_100) * 0.75, 2)

    key_sup = vision_review.key_support if vision_review.key_support is not None else (support_zones[0].mid if support_zones else None)
    key_res = vision_review.key_resistance if vision_review.key_resistance is not None else (resistance_zones[0].mid if resistance_zones else None)

    # Risk rule: invalidation level must remain strictly positive and coherent
    invalidation = forecast.invalidation_price
    if vision_review.invalidation_level and vision_review.invalidation_level > 0:
        if merged_bias == "bullish" and vision_review.invalidation_level < technicals.close:
            invalidation = round(float(vision_review.invalidation_level), 4)
        elif merged_bias == "bearish" and vision_review.invalidation_level > technicals.close:
            invalidation = round(float(vision_review.invalidation_level), 4)

    as_of_utc = (
        ind_df.index[-1].isoformat()
        if isinstance(ind_df.index, pd.DatetimeIndex)
        else dt.datetime.now(dt.timezone.utc).isoformat()
    )

    return ChartAnalysisResult(
        ticker=ticker,
        interval=interval,
        bar_count=len(ind_df),
        as_of_utc=as_of_utc,
        regime=regime,
        technicals=technicals,
        swing_highs=swing_highs,
        swing_lows=swing_lows,
        support_zones=support_zones,
        resistance_zones=resistance_zones,
        trendlines=trendlines,
        patterns=patterns,
        forecast=forecast,
        vision_review=vision_review,
        merged_bias=merged_bias,
        merged_confidence_0_to_100=max(0.0, min(100.0, merged_conf)),
        key_support=key_sup,
        key_resistance=key_res,
        invalidation_level=invalidation,
        recommended_strategy=vision_review.recommended_strategy,
        freshness=freshness_info,
        risk_gate_passed=risk_gate_passed,
        risk_gate_reason=risk_gate_reason,
        chart_png_path=str(chart_output_path) if chart_output_path is not None else None,
        trading_mode=str(safety["trading_mode"]),
        live_trading_enabled=bool(safety["live_trading_enabled"]),
    )


def analyze_ticker_chart(
    ticker: str,
    interval: str = "1h",
    lookback: str = "3mo",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    *,
    enable_vision: bool = True,
    llm_router: Optional[LLMRouter] = None,
    chart_output_path: Optional[Path] = None,
    now_utc: Optional[dt.datetime] = None,
    bars_df: Optional[pd.DataFrame] = None,
    freshness: Optional[Dict[str, Any]] = None,
) -> ChartAnalysisResult:
    """Fetch US Equity/ETF bars via `market_data_feed.py` (or reuse `bars_df`) and run `analyze_chart_dataframe`."""
    cfg = load_chart_desk_config()
    max_age = int(cfg.get("rth_max_age_seconds", 180))
    priority = cfg.get("provider_priority")

    if bars_df is not None and not bars_df.empty:
        bars = bars_df
        eff_ticker = normalize_us_equity_ticker(ticker, target="yfinance")
        eff_freshness = freshness or check_bar_freshness(
            bars,
            interval=interval,
            now_utc=now_utc,
            max_age_seconds=max_age,
        )
    else:
        feed_res = fetch_us_equity_bars(
            ticker=ticker,
            interval=interval,
            lookback=lookback,
            start_date=start_date,
            end_date=end_date,
            check_freshness=True,
            max_age_seconds=max_age,
            now_utc=now_utc,
        )
        bars = feed_res["bars"]
        eff_ticker = feed_res["ticker"]
        eff_freshness = feed_res["freshness"]
        if bars is None or bars.empty:
            raise ValueError(f"No OHLCV bars returned for {ticker} ({interval}).")

    return analyze_chart_dataframe(
        df=bars,
        ticker=eff_ticker,
        interval=interval,
        freshness=eff_freshness,
        now_utc=now_utc,
        max_age_seconds=max_age,
        enable_vision=enable_vision,
        llm_router=llm_router,
        provider_priority=priority,
        chart_output_path=chart_output_path,
    )
