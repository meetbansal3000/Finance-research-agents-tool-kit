"""
Offline unit tests for tools/chart_engine.py (Part 2 - Hybrid Chart Engine).
Tests deterministic indicators, S/R zone clustering, pattern detection,
regime classification, probabilistic forecast cone ordering, PNG rendering,
mocked Vision-LLM merging, quant_only_fallback, and freshness/risk gate safety.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd
import pytest

from tools.chart_engine import (
    ChartAnalysisResult,
    analyze_chart_dataframe,
    build_probabilistic_forecast,
    classify_market_regime,
    cluster_sr_zones,
    compute_indicators,
    detect_patterns,
    detect_swing_points,
    render_chart_png,
)
from tools.llm_router import LLMRouter


def _make_ohlcv_df(
    closes: np.ndarray,
    *,
    spread: float = 1.2,
    volume_base: float = 100_000.0,
    start_utc: Optional[dt.datetime] = None,
    freq: str = "1h",
) -> pd.DataFrame:
    n = len(closes)
    start = start_utc or dt.datetime(2026, 12, 1, 14, 30, tzinfo=dt.timezone.utc)
    idx = pd.date_range(start=start, periods=n, freq=freq, tz="UTC")
    opens = np.roll(closes, 1)
    opens[0] = closes[0] * 0.998
    highs = np.maximum(opens, closes) + spread
    lows = np.minimum(opens, closes) - spread
    vols = np.full(n, volume_base, dtype=float)
    return pd.DataFrame(
        {
            "Open": opens,
            "High": highs,
            "Low": lows,
            "Close": closes,
            "Volume": vols,
        },
        index=idx,
    )


def test_indicators_and_sr_zone_clustering():
    # Oscillating price around 100-110 creating clear swing highs & swing lows
    t = np.linspace(0, 6 * np.pi, 90)
    closes = 105.0 + 5.0 * np.sin(t)
    df = _make_ohlcv_df(closes, spread=0.8)
    ind_df = compute_indicators(df, interval="1h")

    for col in (
        "ema_9",
        "ema_21",
        "ema_50",
        "ema_200",
        "vwap",
        "atr_14",
        "rsi_14",
        "macd",
        "macd_signal",
        "bb_upper",
        "bb_lower",
        "kc_upper",
        "kc_lower",
        "squeeze_on",
    ):
        assert col in ind_df.columns
        assert not ind_df[col].isna().any()

    swing_highs, swing_lows = detect_swing_points(ind_df)
    assert len(swing_highs) >= 2
    assert len(swing_lows) >= 2

    support_zones, resistance_zones = cluster_sr_zones(ind_df, swing_highs, swing_lows)
    assert len(support_zones) >= 1
    assert len(resistance_zones) >= 1
    for z in support_zones + resistance_zones:
        assert z.low < z.high
        assert z.touch_count >= 1


def test_regime_classification_variants():
    # 1. TRENDING_UP
    up_closes = np.linspace(100.0, 145.0, 90)
    up_ind = compute_indicators(_make_ohlcv_df(up_closes, spread=0.6), interval="1h")
    assert classify_market_regime(up_ind) == "TRENDING_UP"

    # 2. TRENDING_DOWN
    down_closes = np.linspace(145.0, 100.0, 90)
    down_ind = compute_indicators(_make_ohlcv_df(down_closes, spread=0.6), interval="1h")
    assert classify_market_regime(down_ind) == "TRENDING_DOWN"

    # 3. RANGING
    t = np.linspace(0, 8 * np.pi, 90)
    rng_closes = 100.0 + 1.5 * np.sin(t)
    rng_ind = compute_indicators(_make_ohlcv_df(rng_closes, spread=0.4), interval="1h")
    assert classify_market_regime(rng_ind) == "RANGING"

    # 4. HIGH_VOL_EXPANSION (sharp volatility spike at the end)
    hv_closes = np.full(80, 100.0)
    hv_df = _make_ohlcv_df(hv_closes, spread=0.3)
    hv_df.iloc[-5:, hv_df.columns.get_loc("High")] = 118.0
    hv_df.iloc[-5:, hv_df.columns.get_loc("Low")] = 82.0
    hv_df.iloc[-1, hv_df.columns.get_loc("Close")] = 112.0
    hv_ind = compute_indicators(hv_df, interval="1h")
    assert classify_market_regime(hv_ind) == "HIGH_VOL_EXPANSION"


def test_pattern_detection_engulfing_squeeze_and_breakout():
    # Bullish engulfing + resistance breakout
    closes = np.array([100.0] * 30 + [103.0, 101.0, 100.0, 101.0, 103.0, 101.0, 100.5, 104.5])
    df = _make_ohlcv_df(closes, spread=0.4)
    # Force penultimate bar bearish and last bar bullish engulfing
    df.iloc[-2, df.columns.get_loc("Open")] = 102.0
    df.iloc[-2, df.columns.get_loc("Close")] = 100.5
    df.iloc[-1, df.columns.get_loc("Open")] = 100.2
    df.iloc[-1, df.columns.get_loc("Close")] = 104.5
    df.iloc[-1, df.columns.get_loc("Volume")] = 220_000.0

    ind_df = compute_indicators(df, interval="1h")
    sh, sl = detect_swing_points(ind_df)
    sup, res = cluster_sr_zones(ind_df, sh, sl)
    patterns = detect_patterns(ind_df, sh, sl, sup, res)
    names = {p.name for p in patterns}
    assert "bullish_engulfing" in names
    assert "resistance_breakout" in names


def test_probabilistic_forecast_cone_ordering():
    closes = np.linspace(100.0, 125.0, 80) + np.sin(np.linspace(0, 4 * np.pi, 80))
    ind_df = compute_indicators(_make_ohlcv_df(closes, spread=0.9), interval="1h")
    sh, sl = detect_swing_points(ind_df)
    sup, res = cluster_sr_zones(ind_df, sh, sl)
    pats = detect_patterns(ind_df, sh, sl, sup, res)
    regime = classify_market_regime(ind_df)

    forecast = build_probabilistic_forecast(ind_df, regime, sup, res, pats)
    assert [h.horizon_bars for h in forecast.horizons] == [5, 10, 20]
    assert 0.0 <= forecast.directional_probability_up <= 1.0
    assert abs((forecast.directional_probability_up + forecast.directional_probability_down) - 1.0) < 1e-3
    assert forecast.invalidation_price > 0

    for h in forecast.horizons:
        assert h.p10 <= h.p25 <= h.p50 <= h.p75 <= h.p90
        assert h.p10 > 0


def test_render_chart_png_bytes_and_file(tmp_path: Path):
    closes = np.linspace(150.0, 165.0, 60) + np.cos(np.linspace(0, 3 * np.pi, 60))
    ind_df = compute_indicators(_make_ohlcv_df(closes, spread=1.0), interval="1h")
    sh, sl = detect_swing_points(ind_df)
    sup, res = cluster_sr_zones(ind_df, sh, sl)
    pats = detect_patterns(ind_df, sh, sl, sup, res)

    out_file = tmp_path / "charts" / "AAPL_1h.png"
    png_bytes = render_chart_png(
        ind_df=ind_df,
        ticker="AAPL",
        interval="1h",
        support_zones=sup,
        resistance_zones=res,
        patterns=pats,
        output_path=out_file,
    )
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert out_file.exists()
    assert out_file.read_bytes() == png_bytes


def test_analyze_chart_with_mocked_vision_and_freshness_gate(tmp_path: Path):
    now_rth = dt.datetime(2026, 12, 14, 16, 0, tzinfo=dt.timezone.utc)  # 11:00 ET (RTH)
    start_fresh = now_rth - dt.timedelta(hours=59)
    closes = np.linspace(200.0, 225.0, 60)
    df_fresh = _make_ohlcv_df(closes, spread=0.8, start_utc=start_fresh, freq="1h")

    def fake_nvidia_vision(**kwargs):
        assert kwargs.get("image_bytes") is not None
        payload = {
            "bias": "bullish",
            "confidence_0_to_100": 82,
            "confirmed_patterns": ["ema_pullback"],
            "key_support": 212.5,
            "key_resistance": 228.0,
            "invalidation_level": 210.0,
            "recommended_strategy": "pullback_continuation_long",
            "rationale": "Clean higher highs above rising EMA21.",
            "provider_used": "nvidia",
        }
        return {"content": json.dumps(payload), "model": "moonshotai/kimi-k3.1-pro"}

    router = LLMRouter(
        provider_priority=["nvidia"],
        provider_invokers={"nvidia": fake_nvidia_vision},
    )
    out_png = tmp_path / "nvda.png"
    result = analyze_chart_dataframe(
        df=df_fresh,
        ticker="NVDA",
        interval="1h",
        now_utc=now_rth,
        max_age_seconds=180,
        enable_vision=True,
        llm_router=router,
        chart_output_path=out_png,
    )

    assert isinstance(result, ChartAnalysisResult)
    assert result.vision_review.quant_only_fallback is False
    assert result.vision_review.provider_used == "nvidia"
    assert result.merged_bias == "bullish"
    assert result.risk_gate_passed is True
    assert result.trading_mode == "paper"
    assert result.live_trading_enabled is False
    assert out_png.exists()

    # Now test stale data during RTH: Vision-LLM MUST NOT override risk_gate_passed=False
    df_stale = _make_ohlcv_df(
        closes,
        spread=0.8,
        start_utc=now_rth - dt.timedelta(hours=70),
        freq="1h",
    )
    stale_res = analyze_chart_dataframe(
        df=df_stale,
        ticker="NVDA",
        interval="1h",
        now_utc=now_rth,
        max_age_seconds=180,
        enable_vision=True,
        llm_router=router,
    )
    assert stale_res.freshness["status"] == "STALE_DATA"
    assert stale_res.risk_gate_passed is False


def test_analyze_chart_quant_only_fallback():
    now_off_hours = dt.datetime(2026, 12, 13, 18, 0, tzinfo=dt.timezone.utc)  # Sunday
    closes = np.linspace(120.0, 100.0, 60)
    df = _make_ohlcv_df(
        closes,
        spread=0.7,
        start_utc=now_off_hours - dt.timedelta(hours=59),
        freq="1h",
    )

    def failing_vision(**_kwargs):
        raise RuntimeError("429 Too Many Requests")

    router = LLMRouter(
        provider_priority=["nvidia"],
        provider_invokers={"nvidia": failing_vision},
    )
    res = analyze_chart_dataframe(
        df=df,
        ticker="MSFT",
        interval="1h",
        now_utc=now_off_hours,
        enable_vision=True,
        llm_router=router,
    )
    assert res.vision_review.quant_only_fallback is True
    assert res.vision_review.provider_used == "quant_only_fallback"
    assert res.merged_bias == "bearish"
    assert res.regime == "TRENDING_DOWN"
    assert res.risk_gate_passed is True


def test_render_chart_png_rejects_path_traversal(tmp_path: Path):
    closes = np.linspace(100.0, 110.0, 40)
    ind_df = compute_indicators(_make_ohlcv_df(closes, spread=0.6), interval="1h")
    sh, sl = detect_swing_points(ind_df)
    sup, res = cluster_sr_zones(ind_df, sh, sl)
    pats = detect_patterns(ind_df, sh, sl, sup, res)

    traversal_path = tmp_path / ".." / ".." / ".." / ".." / "outside_chart.png"
    with pytest.raises(ValueError, match="Unsafe chart output path"):
        render_chart_png(
            ind_df=ind_df,
            ticker="AAPL",
            interval="1h",
            support_zones=sup,
            resistance_zones=res,
            patterns=pats,
            output_path=traversal_path,
        )

    with pytest.raises(ValueError, match="Unsafe chart output path"):
        render_chart_png(
            ind_df=ind_df,
            ticker="AAPL",
            interval="1h",
            support_zones=sup,
            resistance_zones=res,
            patterns=pats,
            output_path=Path("..") / "outside_chart.png",
        )

    with pytest.raises(ValueError, match="Unsafe chart output path"):
        render_chart_png(
            ind_df=ind_df,
            ticker="AAPL",
            interval="1h",
            support_zones=sup,
            resistance_zones=res,
            patterns=pats,
            output_path=str(tmp_path / "bad\x00.png"),
        )


def test_run_pipeline_rejects_unsafe_paths(tmp_path: Path):
    from run_research import run_pipeline

    outside_dir = tmp_path / ".." / ".." / ".." / ".." / "outside_reports_dir"
    with pytest.raises(ValueError, match="Unsafe output directory path"):
        run_pipeline(ticker="AAPL", output_dir=str(outside_dir), perform_refetch=False)

    with pytest.raises(ValueError, match="Unsafe output directory path"):
        run_pipeline(ticker="AAPL", output_dir=str(Path("..") / "outside_reports_dir"), perform_refetch=False)

    with pytest.raises(ValueError, match="Invalid ticker"):
        run_pipeline(ticker="..", output_dir=str(tmp_path / "ok"), perform_refetch=False)
