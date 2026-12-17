"""
tools/autopilot_technicals.py
Stateless OHLCV indicator computation and chart signal summarization for Meridian Auto-Pilot.
Re-exported from `tools/auto_portfolio_manager.py` for full backwards compatibility.
"""

from __future__ import annotations

from typing import Any, Dict

import numpy as np
import pandas as pd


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
