"""
Offline tests for tools/chart_strategy_engine.py, Supabase/SQLite audit schema,
and paper-only risk guardrails.
"""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
from typing import Any, Dict

import numpy as np
import pandas as pd
import pytest

from data.storage import SQLiteStorage, StorageUnavailableError
from tools.chart_engine import ChartAnalysisResult, analyze_chart_dataframe
from tools.chart_strategy_engine import (
    TradeSetup,
    approve_pending_setup,
    build_trade_setup,
    calculate_position_size_shares,
    compute_risk_reward_ratio,
    evaluate_risk_guardrails,
    process_chart_analysis,
    reject_pending_setup,
    select_strategy_for_analysis,
    validate_trade_setup,
)
from tools.paper_trading import PaperTradingEngine


def _make_ohlcv_df(n: int = 80, trend: str = "up", base_price: float = 100.0) -> pd.DataFrame:
    rng = np.random.default_rng(123)
    idx = pd.date_range("2026-01-05 14:30:00+00:00", periods=n, freq="1h")
    drift = 0.25 if trend == "up" else (-0.25 if trend == "down" else 0.0)
    closes = [base_price]
    for _ in range(n - 1):
        step = drift + float(rng.normal(0.0, 0.35))
        closes.append(max(5.0, closes[-1] + step))
    closes_arr = np.array(closes)
    opens = closes_arr - rng.uniform(-0.2, 0.2, size=n)
    highs = np.maximum(opens, closes_arr) + rng.uniform(0.2, 0.7, size=n)
    lows = np.minimum(opens, closes_arr) - rng.uniform(0.2, 0.7, size=n)
    vols = rng.integers(100_000, 500_000, size=n)
    return pd.DataFrame(
        {"Open": opens, "High": highs, "Low": lows, "Close": closes_arr, "Volume": vols},
        index=idx,
    )


def _make_analysis(
    ticker: str = "NVDA",
    regime: str = "TRENDING_UP",
    squeeze_on: bool = False,
    fresh_ok: bool = True,
) -> ChartAnalysisResult:
    df = _make_ohlcv_df(trend="up" if regime != "TRENDING_DOWN" else "down")
    freshness = (
        {"ok": True, "is_fresh": True, "status": "FRESH", "interval": "1h"}
        if fresh_ok
        else {"ok": False, "is_fresh": False, "status": "STALE_DATA", "reason": "Bar >180s old"}
    )
    res = analyze_chart_dataframe(
        df=df,
        ticker=ticker,
        interval="1h",
        freshness=freshness,
        enable_vision=False,
    )
    res.regime = regime  # type: ignore[assignment]
    res.technicals.squeeze_on = squeeze_on
    return res


def _make_paper_engine(tmp_path: Path, equity: float = 100_000.0, n_positions: int = 0) -> PaperTradingEngine:
    pf_file = tmp_path / "paper_portfolio.json"
    pe = PaperTradingEngine(
        initial_capital=equity,
        currency="USD",
        max_position_size_pct=0.20,
        enforce_journal_gate=True,
        portfolio_file=str(pf_file),
    )
    if n_positions > 0:
        data = pe.load_portfolio()
        data["positions"] = [
            {
                "position_id": f"POS_{i}",
                "symbol": f"SYM{i}",
                "asset_class": "Equities",
                "side": "BUY",
                "quantity": 10.0,
                "entry_price": 100.0,
                "current_price": 100.0,
            }
            for i in range(n_positions)
        ]
        pe.save_portfolio(data)
    return pe


def test_regime_to_strategy_mapping() -> None:
    assert select_strategy_for_analysis(_make_analysis(regime="TRENDING_UP")) == "ema_pullback_continuation"
    assert select_strategy_for_analysis(_make_analysis(regime="TRENDING_DOWN")) == "ema_pullback_continuation"
    assert select_strategy_for_analysis(_make_analysis(regime="HIGH_VOL_EXPANSION")) == "sr_volatility_breakout"
    assert select_strategy_for_analysis(_make_analysis(regime="RANGING", squeeze_on=True)) == "sr_volatility_breakout"
    assert select_strategy_for_analysis(_make_analysis(regime="RANGING", squeeze_on=False)) == "vwap_sr_mean_reversion"


def test_one_percent_risk_position_sizing() -> None:
    equity = 100_000.0
    entry = 100.0
    stop_loss = 96.0  # $4 risk per share -> max 1% ($1,000) => 250 shares, capped at 20% notional (200 shares)
    shares = calculate_position_size_shares(paper_equity=equity, entry_price=entry, stop_loss=stop_loss)
    assert shares == 200
    assert shares * abs(entry - stop_loss) <= equity * 0.01

    # Wider stop where 1% risk is the binding constraint: $10 risk/share -> 100 shares ($10k notional < 20%)
    shares_risk_bound = calculate_position_size_shares(paper_equity=equity, entry_price=100.0, stop_loss=90.0)
    assert shares_risk_bound == 100
    assert shares_risk_bound * 10.0 == 1_000.0

    analysis = _make_analysis(regime="TRENDING_UP")
    setup, reason = build_trade_setup(analysis, paper_equity=equity)
    assert setup is not None, reason
    assert setup.position_size_shares * abs(setup.entry_price - setup.stop_loss) <= equity * 0.01 + 1e-6


def test_two_percent_drawdown_trips_kill_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    sentinel = tmp_path / "alerts" / "KILL_SWITCH"
    storage = SQLiteStorage(db_path=tmp_path / "test.db")

    try:
        ok, reason, _ = evaluate_risk_guardrails(
            paper_equity=97_800.0,
            day_start_equity=100_000.0,
            open_positions_count=0,
            freshness={"ok": True, "status": "FRESH"},
            strict_cloud=False,
            storage=storage,
            kill_switch_sentinel_paths=[str(sentinel)],
            alerts_kill_switch_path=sentinel,
        )
        assert ok is False
        assert "DAILY_DRAWDOWN_LIMIT_BREACHED" in reason
        assert os.environ.get("TRADING_KILL_SWITCH") == "1"
        assert sentinel.is_file()
        assert "DAILY_DRAWDOWN" in sentinel.read_text(encoding="utf-8") or "2.20%" in sentinel.read_text(encoding="utf-8")
    finally:
        os.environ.pop("TRADING_KILL_SWITCH", None)


def test_max_five_concurrent_positions_blocks_new_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    storage = SQLiteStorage(db_path=tmp_path / "test.db")
    pe = _make_paper_engine(tmp_path, equity=100_000.0, n_positions=5)
    analysis = _make_analysis(regime="TRENDING_UP")

    res = process_chart_analysis(
        analysis,
        paper_engine=pe,
        strict_cloud=False,
        storage=storage,
        kill_switch_sentinel_paths=[str(tmp_path / "alerts" / "KILL_SWITCH")],
    )
    assert res["ok"] is False
    assert res["status"] == "BLOCKED"
    assert "MAX_CONCURRENT_POSITIONS_REACHED" in res["reason"]


def test_rr_below_1_5_and_mandatory_sl_tp_rejected() -> None:
    # R:R = 1.0 (< 1.5) -> rejected
    ok_rr, rr, msg_rr = compute_risk_reward_ratio("BUY", entry_price=100.0, stop_loss=95.0, take_profit=105.0)
    assert ok_rr is False
    assert rr == 1.0
    assert "RISK_REWARD_BELOW_MINIMUM" in msg_rr

    # Missing / invalid SL or TP -> rejected
    ok_sl, _, msg_sl = compute_risk_reward_ratio("BUY", entry_price=100.0, stop_loss=0.0, take_profit=110.0)
    assert ok_sl is False
    assert "MISSING_OR_INVALID_BRACKET" in msg_sl

    ok_dir, _, msg_dir = compute_risk_reward_ratio("BUY", entry_price=100.0, stop_loss=102.0, take_profit=110.0)
    assert ok_dir is False
    assert "INVALID_BUY_BRACKET" in msg_dir

    bad_setup = TradeSetup(
        symbol="AAPL",
        timeframe="1h",
        strategy_id="ema_pullback_continuation",
        side="BUY",
        entry_price=100.0,
        stop_loss=95.0,
        take_profit=105.0,
        risk_reward_ratio=1.0,
        position_size_shares=10,
        confidence=70.0,
        rationale="Test R:R < 1.5",
    )
    valid, valid_msg = validate_trade_setup(bad_setup, paper_equity=100_000.0)
    assert valid is False
    assert "RISK_REWARD_BELOW_MINIMUM" in valid_msg


def test_stale_data_and_strict_cloud_failure_block_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    storage = SQLiteStorage(db_path=tmp_path / "test.db")
    pe = _make_paper_engine(tmp_path, equity=100_000.0)

    # STALE_DATA blocks
    stale_analysis = _make_analysis(fresh_ok=False)
    res = process_chart_analysis(
        stale_analysis,
        paper_engine=pe,
        strict_cloud=False,
        storage=storage,
        kill_switch_sentinel_paths=[str(tmp_path / "alerts" / "KILL_SWITCH")],
    )
    assert res["ok"] is False
    assert res["status"] == "BLOCKED"
    assert "STALE_DATA" in res["reason"]

    # get_storage(strict_cloud=True) failure blocks
    def _raise_unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise StorageUnavailableError("Supabase unreachable")

    monkeypatch.setattr("tools.chart_strategy_engine.get_storage", _raise_unavailable)
    ok_cloud, cloud_reason, _ = evaluate_risk_guardrails(
        paper_equity=100_000.0,
        open_positions_count=0,
        freshness={"ok": True, "status": "FRESH"},
        strict_cloud=True,
        storage=None,
        kill_switch_sentinel_paths=[str(tmp_path / "alerts" / "KILL_SWITCH")],
    )
    assert ok_cloud is False
    assert "STRICT_CLOUD_STORAGE_UNAVAILABLE" in cloud_reason


def test_semi_auto_staging_approve_and_reject(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    storage = SQLiteStorage(db_path=tmp_path / "test.db")
    pe = _make_paper_engine(tmp_path, equity=100_000.0)
    analysis = _make_analysis(ticker="AAPL", regime="TRENDING_UP")

    cfg: Dict[str, Any] = {
        "trading_mode": "paper",
        "live_trading_enabled": False,
        "default_preset": "swing_trend",
        "presets": {"swing_trend": {"execution_tf": "1h", "trend_tf": "1d", "lookback": "3mo"}},
        "auto_paper_enabled": {},
    }

    staged = process_chart_analysis(
        analysis,
        paper_engine=pe,
        strict_cloud=False,
        storage=storage,
        config=cfg,
        kill_switch_sentinel_paths=[str(tmp_path / "alerts" / "KILL_SWITCH")],
    )
    assert staged["ok"] is True
    assert staged["status"] == "PENDING_APPROVAL"
    setup_id = staged["setup_id"]
    assert setup_id is not None

    # Verify chart_analyses audit row & outcome update
    analyses = storage.fetch_chart_analyses(ticker="AAPL")
    assert len(analyses) == 1
    assert analyses[0]["strategy_selected"] == "ema_pullback_continuation"
    assert storage.update_chart_analysis_outcome(analyses[0]["id"], realized_price_horizon=112.5, direction_hit=True)

    # Approve staged setup -> executes paper bracket order via JournalGate
    approved = approve_pending_setup(
        setup_id,
        paper_engine=pe,
        strict_cloud=False,
        storage=storage,
        kill_switch_sentinel_paths=[str(tmp_path / "alerts" / "KILL_SWITCH")],
        current_time=dt.datetime(2026, 1, 6, 15, 0, tzinfo=dt.timezone.utc),
    )
    assert approved["ok"] is True
    assert approved["status"] == "EXECUTED"
    assert approved["client_order_id"]
    trades = storage.fetch_trades(mode="paper", ticker="AAPL")
    assert len(trades) == 1
    assert trades[0]["client_order_id"] == approved["client_order_id"]

    # Stage another and reject it
    staged2 = process_chart_analysis(
        analysis,
        paper_engine=pe,
        strict_cloud=False,
        storage=storage,
        config=cfg,
        kill_switch_sentinel_paths=[str(tmp_path / "alerts" / "KILL_SWITCH")],
    )
    rejected = reject_pending_setup(staged2["setup_id"], strict_cloud=False, storage=storage)
    assert rejected["ok"] is True
    assert rejected["status"] == "REJECTED"


def test_per_ticker_auto_paper_routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    storage = SQLiteStorage(db_path=tmp_path / "test.db")
    pe = _make_paper_engine(tmp_path, equity=100_000.0)
    analysis = _make_analysis(ticker="NVDA", regime="HIGH_VOL_EXPANSION")

    cfg: Dict[str, Any] = {
        "trading_mode": "paper",
        "live_trading_enabled": False,
        "default_preset": "swing_trend",
        "presets": {"swing_trend": {"execution_tf": "1h", "trend_tf": "1d", "lookback": "3mo"}},
        "auto_paper_enabled": {"NVDA": True},
    }

    res = process_chart_analysis(
        analysis,
        paper_engine=pe,
        strict_cloud=False,
        storage=storage,
        config=cfg,
        kill_switch_sentinel_paths=[str(tmp_path / "alerts" / "KILL_SWITCH")],
        current_time=dt.datetime(2026, 1, 6, 15, 0, tzinfo=dt.timezone.utc),
    )
    assert res["ok"] is True
    assert res["status"] == "EXECUTED"
    assert res["mode"] == "auto_paper"
    assert res["client_order_id"]

    pf = pe.load_portfolio()
    assert len(pf["positions"]) == 1
    assert pf["positions"][0]["symbol"] == "NVDA"
    assert pf["positions"][0]["stop_loss_price"] is not None
    assert pf["positions"][0]["take_profit_price"] is not None
