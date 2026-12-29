"""
tests/test_orb_friction_guard.py
Offline unit & integration tests for the Intraday ORB Pre-Trade TCA Friction & Liquidity Gate.
"""

from __future__ import annotations

import json

import numpy as np
import pandas as pd

from tools.auto_portfolio_manager import (
    AutoPilotConfig,
    AutoPortfolioManager,
    evaluate_orb_tca_liquidity_gate,
)
from tools.desk_config import DeskV2Config
from tools.paper_trading import PaperTradingEngine


def _make_ohlcv(
    n: int = 90,
    start: float = 100.0,
    drift: float = 0.008,
    vol: float = 0.010,
    volume: float = 3_000_000.0,
    seed: int = 17,
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.date_range(end=pd.Timestamp("2026-12-23"), periods=n, freq="B")
    closes = [start]
    for _ in range(n - 1):
        closes.append(max(1.0, closes[-1] * (1.0 + drift + rng.normal(0.0, vol))))
    c_arr = np.array(closes)
    return pd.DataFrame(
        {
            "Open": c_arr * 0.997,
            "High": c_arr * 1.01,
            "Low": c_arr * 0.99,
            "Close": c_arr,
            "Volume": np.full(n, float(volume)),
        },
        index=dates,
    )


def test_orb_gate_blocks_illiquid_midcap_adv_floor():
    # Thin mid-cap (e.g., HNI-like): $45 * 350k shares = $15.75M < $25M ADV floor
    res = evaluate_orb_tca_liquidity_gate(
        symbol="HNI",
        side="BUY",
        quantity=100,
        entry_price=45.0,
        stop_loss_price=43.65,
        take_profit_price=48.15,
        avg_volume=350_000.0,
        volume_data_available=True,
        daily_volatility_pct=2.2,
    )
    assert res["allowed"] is False
    assert res["rule"] == "ORB_LIQUIDITY_FLOOR"
    assert res["adv_usd"] == 15_750_000.0
    assert "ORB_LIQUIDITY_FLOOR" in res["rejection_reason"]

    # When volume data is unavailable, ADV floor is skipped rather than falsely rejecting
    res_no_vol = evaluate_orb_tca_liquidity_gate(
        symbol="NVDA",
        side="BUY",
        quantity=20,
        entry_price=180.0,
        stop_loss_price=174.60,
        take_profit_price=192.60,
        avg_volume=None,
        volume_data_available=False,
        daily_volatility_pct=1.8,
    )
    assert res_no_vol["adv_usd"] is None
    assert res_no_vol["allowed"] is True


def test_orb_gate_blocks_high_roundtrip_tca_bps_and_reward_share():
    # Volatile mid-cap passing $25M ADV ($36M), but 1m participation + high vol drives round-trip TCA > 25 bps
    res_bps = evaluate_orb_tca_liquidity_gate(
        symbol="ENPH",
        side="BUY",
        quantity=400,
        entry_price=60.0,
        stop_loss_price=57.60,
        take_profit_price=65.40,
        avg_volume=600_000.0,
        volume_data_available=True,
        daily_volatility_pct=4.5,
    )
    assert res_bps["allowed"] is False
    assert res_bps["rule"] == "ORB_TCA_FRICTION_CAP"
    assert res_bps["roundtrip_friction_bps"] > 25.0

    # Low bps (<= 25 bps), but tiny take-profit distance (+0.12% = 12 bps) causes friction > 25% of expected reward
    res_share = evaluate_orb_tca_liquidity_gate(
        symbol="LVS",
        side="BUY",
        quantity=200,
        entry_price=50.0,
        stop_loss_price=49.98,
        take_profit_price=50.06,
        avg_volume=4_000_000.0,
        volume_data_available=True,
        daily_volatility_pct=1.6,
    )
    assert res_share["allowed"] is False
    assert res_share["rule"] == "ORB_TCA_FRICTION_CAP"
    assert res_share["roundtrip_friction_bps"] <= 25.0
    assert res_share["friction_to_reward_pct"] > 25.0


def test_orb_gate_blocks_inadequate_net_rr_after_friction():
    # Gross R:R is 1.85x (SL=1.0%, TP=1.85%), low bps (<= 25), but friction drops net R:R below 1.80x
    res = evaluate_orb_tca_liquidity_gate(
        symbol="AMD",
        side="BUY",
        quantity=150,
        entry_price=100.0,
        stop_loss_price=99.0,
        take_profit_price=101.85,
        avg_volume=4_000_000.0,
        volume_data_available=True,
        daily_volatility_pct=1.8,
    )
    assert res["allowed"] is False
    assert res["rule"] == "ORB_TCA_FRICTION_CAP"
    assert res["roundtrip_friction_bps"] <= 25.0
    assert res["friction_to_reward_pct"] <= 25.0
    assert res["net_rr"] < 1.8


def test_orb_gate_allows_liquid_large_cap_long_and_short():
    long_ok = evaluate_orb_tca_liquidity_gate(
        symbol="NVDA",
        side="BUY",
        quantity=200,
        entry_price=180.0,
        stop_loss_price=174.60,
        take_profit_price=192.60,
        avg_volume=40_000_000.0,
        volume_data_available=True,
        daily_volatility_pct=2.2,
    )
    assert long_ok["allowed"] is True
    assert long_ok["rule"] == "OK"
    assert long_ok["adv_usd"] >= 25_000_000.0
    assert long_ok["roundtrip_friction_bps"] <= 25.0
    assert long_ok["friction_to_reward_pct"] <= 25.0
    assert long_ok["net_rr"] >= 1.8

    short_ok = evaluate_orb_tca_liquidity_gate(
        symbol="TSLA",
        side="SELL",
        quantity=100,
        entry_price=250.0,
        stop_loss_price=257.50,
        take_profit_price=232.50,
        avg_volume=35_000_000.0,
        volume_data_available=True,
        daily_volatility_pct=2.4,
    )
    assert short_ok["allowed"] is True
    assert short_ok["rule"] == "OK"
    assert short_ok["net_rr"] >= 1.8


def test_auto_portfolio_manager_blocks_illiquid_and_high_friction_orb_logs_blocked_trades(tmp_path):
    pf_path = tmp_path / "pf.json"
    blocked_path = tmp_path / "blocked_trades.jsonl"
    pe = PaperTradingEngine(portfolio_file=str(pf_path), initial_capital=500_000.0, enforce_journal_gate=False)

    desk_cfg = DeskV2Config(
        enable_sector_beta_caps=False,
        enable_macro_regime_gate=False,
        max_single_position_pct=0.25,
    )
    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "ap_cfg.json"),
        state_path=str(tmp_path / "ap_state.json"),
        log_path=str(tmp_path / "ap_log.jsonl"),
        desk_v2_config=desk_cfg,
        blocked_trades_log_path=str(blocked_path),
        shadow_trades_log_path=str(tmp_path / "shadow_trades.jsonl"),
    )
    mgr.update_config(
        AutoPilotConfig(
            enabled=True,
            allow_after_hours_paper=True,
            auto_deploy_cash=True,
            enable_day_trading_mode=True,
            enforce_day_trader_skill=True,
            enable_ai_committee_gate=False,
            enable_news_due_diligence=False,
            enable_news_discovery=False,
            enable_dynamic_watchlist=False,
            enable_vol_adjusted_limits=False,
            max_new_entries_per_cycle=3,
            max_deploy_equity_pct=0.12,
            cash_reserve_usd=25_000.0,
            min_deploy_buffer_usd=10_000.0,
            min_order_usd=1_000.0,
        )
    )

    # 1. HNI: illiquid thin mid-cap (ADV_usd ~$10M < $25M) -> blocked by ORB_LIQUIDITY_FLOOR
    hni_df = _make_ohlcv(90, start=20.0, drift=0.008, vol=0.007, volume=250_000.0, seed=11)
    # 2. ENPH: meets $25M ADV (~$45M) with 600k vol, high volatility causes >25 bps round-trip TCA -> blocked by ORB_TCA_FRICTION_CAP
    enph_df = _make_ohlcv(90, start=40.0, drift=0.011, vol=0.032, volume=600_000.0, seed=29)
    # 3. NVDA: liquid large-cap ($7.2B+ ADV, low friction) -> passes and executes ORB entry
    nvda_df = _make_ohlcv(90, start=100.0, drift=0.007, vol=0.008, volume=40_000_000.0, seed=41)

    quotes = {
        "HNI": float(hni_df["Close"].iloc[-1]),
        "ENPH": float(enph_df["Close"].iloc[-1]),
        "NVDA": float(nvda_df["Close"].iloc[-1]),
    }
    ohlcv_map = {"HNI": hni_df, "ENPH": enph_df, "NVDA": nvda_df}

    res = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override=quotes,
        intraday_ohlcv_override=ohlcv_map,
        daily_ohlcv_override=ohlcv_map,
        long_candidates=["HNI", "ENPH", "NVDA"],
        short_candidates=[],
    )

    hni_blocks = [a for a in res["actions_taken"] if a.get("symbol") == "HNI" and a.get("rule") == "ORB_LIQUIDITY_FLOOR"]
    enph_blocks = [a for a in res["actions_taken"] if a.get("symbol") == "ENPH" and a.get("rule") == "ORB_TCA_FRICTION_CAP"]
    nvda_opens = [a for a in res["actions_taken"] if a.get("symbol") == "NVDA" and a.get("action") == "OPEN_LONG" and a.get("ok")]

    assert len(hni_blocks) == 1
    assert len(enph_blocks) == 1
    assert len(nvda_opens) == 1
    assert nvda_opens[0]["orb_tca_gate"]["allowed"] is True

    positions = pe.load_portfolio()["positions"]
    assert [p["symbol"] for p in positions] == ["NVDA"]
    assert positions[0]["signal_source"] == "day-trader-skill ORB"

    blocked_rows = [json.loads(line) for line in blocked_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r["symbol"] == "HNI" and r["rule"] == "ORB_LIQUIDITY_FLOOR" and r["signal_source"] == "day-trader-skill ORB" for r in blocked_rows)
    assert any(r["symbol"] == "ENPH" and r["rule"] == "ORB_TCA_FRICTION_CAP" and r["signal_source"] == "day-trader-skill ORB" for r in blocked_rows)


def test_auto_portfolio_manager_blocks_low_net_rr_orb_setup_end_to_end(tmp_path):
    pf_path = tmp_path / "pf.json"
    blocked_path = tmp_path / "blocked_trades.jsonl"
    pe = PaperTradingEngine(portfolio_file=str(pf_path), initial_capital=500_000.0, enforce_journal_gate=False)

    # Disable vol-targeted sizing so static intraday SL/TP (4.0% / 7.2% = 1.80x gross R:R) are used
    desk_cfg = DeskV2Config(
        enable_vol_targeted_sizing=False,
        enable_sector_beta_caps=False,
        enable_macro_regime_gate=False,
        max_single_position_pct=0.20,
    )
    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "ap_cfg.json"),
        state_path=str(tmp_path / "ap_state.json"),
        log_path=str(tmp_path / "ap_log.jsonl"),
        desk_v2_config=desk_cfg,
        blocked_trades_log_path=str(blocked_path),
        shadow_trades_log_path=str(tmp_path / "shadow_trades.jsonl"),
    )
    mgr.update_config(
        AutoPilotConfig(
            enabled=True,
            allow_after_hours_paper=True,
            auto_deploy_cash=True,
            enable_day_trading_mode=True,
            enforce_day_trader_skill=True,
            day_trader_min_rr=1.5,
            intraday_stop_loss_pct=4.0,
            intraday_take_profit_pct=7.2,
            enable_ai_committee_gate=False,
            enable_news_due_diligence=False,
            enable_news_discovery=False,
            enable_dynamic_watchlist=False,
            enable_vol_adjusted_limits=False,
            max_deploy_equity_pct=0.10,
            cash_reserve_usd=25_000.0,
            min_deploy_buffer_usd=10_000.0,
            min_order_usd=1_000.0,
        )
    )

    nvda_df = _make_ohlcv(90, start=100.0, drift=0.007, vol=0.008, volume=40_000_000.0, seed=41)
    res = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"NVDA": float(nvda_df["Close"].iloc[-1])},
        intraday_ohlcv_override={"NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
        long_candidates=["NVDA"],
        short_candidates=[],
    )

    opens = [a for a in res["actions_taken"] if a.get("action") == "OPEN_LONG" and a.get("ok")]
    blocks = [a for a in res["actions_taken"] if a.get("rule") == "ORB_TCA_FRICTION_CAP"]
    assert opens == []
    assert len(blocks) == 1
    assert "net R:R after TCA friction" in blocks[0]["msg"]
    assert pe.load_portfolio()["positions"] == []
