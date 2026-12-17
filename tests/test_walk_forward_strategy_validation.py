"""
tests/test_walk_forward_strategy_validation.py
Regression tests for Task 3.1:
- Multi-year TCA-adjusted AutoPortfolioManager walk-forward validation (WFE & net alpha vs SPY)
- allow_synthetic_fallback=False fails loudly when market history is unavailable
- BacktestSandbox.run_autopilot_walk_forward integration + report generation
- scripts.replay_harness._load_csv_bar_steps completed-day resampling
- Non-blocking walk_forward_summary metadata in promotion_scorecard
"""

from __future__ import annotations

import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

ET_TZ = ZoneInfo("America/New_York")


def _make_daily_ohlcv(n_days: int = 300, *, start_price: float = 100.0, drift: float = 0.0012, vol: float = 0.012, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.date_range(end=datetime.datetime(2026, 12, 16, 16, 0, tzinfo=ET_TZ), periods=n_days, freq="B")
    shocks = rng.normal(drift, vol, size=n_days)
    closes = [start_price]
    for s in shocks[:-1]:
        closes.append(max(5.0, closes[-1] * (1.0 + float(s))))
    c_arr = np.asarray(closes, dtype=float)
    o_arr = c_arr * (1.0 - 0.002)
    h_arr = np.maximum(o_arr, c_arr) * 1.008
    l_arr = np.minimum(o_arr, c_arr) * 0.992
    v_arr = np.full(n_days, 2_500_000.0)
    return pd.DataFrame(
        {"Open": o_arr, "High": h_arr, "Low": l_arr, "Close": c_arr, "Volume": v_arr},
        index=idx,
    )


def test_autopilot_walk_forward_strict_fallback_and_tca_metrics(tmp_path, monkeypatch):
    import yfinance as yf
    from tools.backtest import BacktestSandbox
    from tools.calc.walk_forward_backtest import WalkForwardBacktester, run_autopilot_walk_forward

    monkeypatch.setattr(yf, "download", lambda *a, **kw: pd.DataFrame())
    with pytest.raises(ValueError, match="allow_synthetic_fallback=False"):
        run_autopilot_walk_forward(
            tickers=["NVDA"],
            benchmark="SPY",
            train_window=90,
            test_window=40,
            allow_synthetic_fallback=False,
        )

    ohlcv_map = {
        "NVDA": _make_daily_ohlcv(260, start_price=110.0, drift=0.0018, vol=0.014, seed=11),
        "AAPL": _make_daily_ohlcv(260, start_price=180.0, drift=0.0010, vol=0.011, seed=22),
        "SPY": _make_daily_ohlcv(260, start_price=480.0, drift=0.0004, vol=0.009, seed=33),
    }

    wf_bt = WalkForwardBacktester(initial_capital=200_000.0)
    res = wf_bt.run_autopilot_walk_forward(
        tickers=["NVDA", "AAPL"],
        benchmark="SPY",
        train_window=100,
        test_window=45,
        step_days=45,
        ohlcv_map=ohlcv_map,
        allow_synthetic_fallback=False,
    )
    assert res["strategy"] == "AutoPortfolioManager_WalkForward"
    assert res["data_source"] == "CALLER_OHLCV"
    assert len(res["windows"]) >= 2
    assert "wfe_ratio" in res["walk_forward_efficiency"]
    assert "net_alpha_vs_spy_pct" in res
    assert len(res["daily_equity"]) > 45
    assert res["total_tca_cost_usd"] >= 0.0

    sandbox = BacktestSandbox(output_dir=str(tmp_path))
    sb_res = sandbox.run_autopilot_walk_forward(
        tickers=["NVDA", "AAPL"],
        benchmark="SPY",
        train_window=100,
        test_window=45,
        step_days=45,
        ohlcv_map=ohlcv_map,
        initial_capital=200_000.0,
    )
    assert sb_res["net_alpha_vs_spy_pct"] == res["net_alpha_vs_spy_pct"]
    assert list(tmp_path.glob("walk_forward_autopilot_*.md"))


def test_replay_csv_resamples_completed_days_and_scorecard_attaches_wf(tmp_path):
    from scripts.replay_harness import _load_csv_bar_steps
    from tools.promotion_scorecard import evaluate_promotion_scorecard

    # 3 trading days * 15 1m bars/day = 45 bars
    rows = []
    px = 120.0
    for day_offset in (14, 15, 16):
        day_start = datetime.datetime(2026, 12, day_offset, 9, 30, tzinfo=ET_TZ)
        for m in range(15):
            ts = day_start + datetime.timedelta(minutes=m)
            px = round(px + 0.25, 2)
            rows.append({
                "timestamp": ts.isoformat(),
                "Open": px - 0.1,
                "High": px + 0.2,
                "Low": px - 0.2,
                "Close": px,
                "Volume": 10000,
            })
    pd.DataFrame(rows).to_csv(tmp_path / "NVDA.csv", index=False)

    ds = _load_csv_bar_steps(tmp_path, session_date="2026-12-16")
    last_step = ds["steps"][-1]
    daily_df = last_step["daily_ohlcv"]["NVDA"]
    intraday_df = last_step["intraday_ohlcv"]["NVDA"]
    # Daily bars must contain ONLY completed prior calendar days (< Dec 16), never Dec 16 or 1m rows
    assert len(daily_df) == 2
    assert max(daily_df.index.tz_convert(ET_TZ).date) == datetime.date(2026, 12, 15)
    assert len(intraday_df) >= 20

    sc = evaluate_promotion_scorecard(
        journal_dir=tmp_path,
        reports_dir=tmp_path,
        portfolio_state={"initial_cash": 100_000.0, "positions": [], "closed_trades": []},
        drift_summaries=[],
        eod_audits=[],
        blocked_trades=[],
        shadow_trades=[],
        walk_forward_summary={"walk_forward_efficiency": {"wfe_ratio": 0.72}, "net_alpha_vs_spy_pct": 3.4},
    )
    assert sc["status"] == "IN_PROGRESS"
    assert len(sc["gates"]) == 6
    assert sc["walk_forward"]["available"] is True
    assert sc["walk_forward"]["wfe_ratio"] == 0.72
