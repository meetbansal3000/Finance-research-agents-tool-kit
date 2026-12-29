"""Offline unit & integration tests for wiring PortfolioRiskEngine into AutoPortfolioManager."""

from __future__ import annotations

import datetime
import json
import math
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from tools.auto_portfolio_manager import (
    AutoPilotConfig,
    AutoPortfolioManager,
    load_auto_pilot_state,
    save_auto_pilot_state,
)
from tools.desk_config import DeskV2Config
from tools.paper_trading import PaperTradingEngine
from tools.risk_engine import PortfolioRiskConfig


def _make_ohlcv(
    n: int = 90,
    start: float = 100.0,
    drift: float = 0.008,
    vol: float = 0.008,
    seed: int = 42,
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
            "Volume": np.full(n, 3_000_000.0),
        },
        index=dates,
    )


def _write_macro_parquet(path, rows: list[dict]) -> None:
    df = pd.DataFrame(rows)
    df.to_parquet(path, index=False)


def _make_manager(
    tmp_path,
    *,
    initial_capital: float = 200_000.0,
    risk_config: PortfolioRiskConfig | None = None,
    desk_v2_config: DeskV2Config | None = None,
    macro_parquet_path=None,
):
    pf = tmp_path / "portfolio.json"
    cfg_path = tmp_path / "ap_config.json"
    state_path = tmp_path / "ap_state.json"
    log_path = tmp_path / "ap_log.jsonl"
    blocked_path = tmp_path / "blocked_trades.jsonl"
    shadow_path = tmp_path / "shadow_trades.jsonl"

    pe = PaperTradingEngine(
        portfolio_file=str(pf),
        initial_capital=initial_capital,
        enforce_journal_gate=False,
    )
    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(cfg_path),
        state_path=str(state_path),
        log_path=str(log_path),
        desk_v2_config=desk_v2_config
        or DeskV2Config(
            enable_vol_targeted_sizing=False,
            enable_sector_beta_caps=False,
            enable_macro_regime_gate=False,
            max_single_position_pct=0.50,
            max_sector_gross_pct=1.0,
            max_net_beta_exposure=2.0,
        ),
        blocked_trades_log_path=str(blocked_path),
        shadow_trades_log_path=str(shadow_path),
        risk_config=risk_config,
        macro_parquet_path=str(macro_parquet_path) if macro_parquet_path is not None else None,
    )
    return pe, mgr, blocked_path, state_path


def test_portfolio_risk_engine_volatility_target_scales_and_blocks(tmp_path) -> None:
    macro_pq = tmp_path / "macro_daily.parquet"
    _write_macro_parquet(
        macro_pq,
        [
            {"date": pd.Timestamp("2026-12-22"), "DGS3MO": 4.0, "VIXCLS": 12.0, "T10Y2Y": 0.80},
            {"date": pd.Timestamp("2026-12-23"), "DGS3MO": 4.0, "VIXCLS": 12.0, "T10Y2Y": 0.80},
        ],
    )
    # Strict 4% portfolio ann vol target; single position up to 35% allowed by DeskV2/PortfolioRisk single cap
    risk_cfg = PortfolioRiskConfig(
        target_ann_vol=0.04,
        max_leverage=1.0,
        max_net_exposure=1.0,
        max_single_weight=0.35,
        max_sector_weight=0.50,
    )
    pe, mgr, blocked_path, _ = _make_manager(
        tmp_path,
        initial_capital=200_000.0,
        risk_config=risk_cfg,
        macro_parquet_path=macro_pq,
    )
    mgr.update_config(
        AutoPilotConfig(
            enabled=True,
            allow_after_hours_paper=True,
            auto_deploy_cash=True,
            enforce_day_trader_skill=False,
            enable_ai_committee_gate=False,
            enable_news_due_diligence=False,
            enable_news_discovery=False,
            enable_dynamic_watchlist=False,
            enable_vol_adjusted_limits=False,
            max_deploy_equity_pct=0.25,
            cash_reserve_usd=10_000.0,
            min_deploy_buffer_usd=5_000.0,
            min_order_usd=1_000.0,
        )
    )

    # High-vol bullish NVDA (~35% annualized daily vol: 0.022 * sqrt(252) ~ 0.349)
    nvda_df = _make_ohlcv(90, start=100.0, drift=0.012, vol=0.022, seed=17)
    nvda_px = float(nvda_df["Close"].iloc[-1])

    res1 = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"NVDA": nvda_px},
        intraday_ohlcv_override={"NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
        long_candidates=["NVDA"],
        short_candidates=[],
    )
    opens1 = [a for a in res1["actions_taken"] if a.get("action") == "OPEN_LONG" and a.get("ok")]
    assert len(opens1) == 1
    pr_meta = opens1[0]["portfolio_risk"]
    assert pr_meta["scaled"] is True
    assert pr_meta["projected_portfolio_vol"] <= 0.041
    # Must be meaningfully smaller than unscaled 25% ($50k) because 0.04 / 0.35 ~ 11.4%
    assert opens1[0]["qty"] * nvda_px < 35_000.0

    # Now fill SPY so portfolio vol is already >= 0.04, and try opening QQQ -> must block
    pe.execute_trade("SPY", "Equities", "BUY", quantity=400.0, price=200.0, queue_if_closed=False)
    qqq_df = _make_ohlcv(90, start=100.0, drift=0.010, vol=0.020, seed=29)
    spy_df = _make_ohlcv(90, start=200.0, drift=0.002, vol=0.018, seed=31)
    qqq_px = float(qqq_df["Close"].iloc[-1])

    res2 = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"NVDA": nvda_px, "SPY": 200.0, "QQQ": qqq_px},
        intraday_ohlcv_override={"NVDA": nvda_df, "SPY": spy_df, "QQQ": qqq_df},
        daily_ohlcv_override={"SPY": spy_df, "QQQ": qqq_df},
        long_candidates=["QQQ"],
        short_candidates=[],
    )
    vol_blocks = [a for a in res2["actions_taken"] if a.get("action") == "PORTFOLIO_RISK_BLOCK_PORTFOLIO_VOLATILITY_TARGET"]
    assert len(vol_blocks) == 1
    assert vol_blocks[0]["symbol"] == "QQQ"
    assert vol_blocks[0]["ok"] is False

    blocked_lines = [json.loads(line) for line in blocked_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("rule") == "PORTFOLIO_VOLATILITY_TARGET" and r.get("symbol") == "QQQ" for r in blocked_lines)


def test_portfolio_risk_engine_gross_and_net_exposure_caps(tmp_path) -> None:
    macro_pq = tmp_path / "macro_daily.parquet"
    _write_macro_parquet(
        macro_pq,
        [
            {"date": pd.Timestamp("2026-12-22"), "DGS3MO": 4.0, "VIXCLS": 12.0, "T10Y2Y": 0.80},
            {"date": pd.Timestamp("2026-12-23"), "DGS3MO": 4.0, "VIXCLS": 12.0, "T10Y2Y": 0.80},
        ],
    )

    # 1. Gross exposure cap: SPY at 58% with max_leverage=0.60 -> only 2% ($2k) left (< min_order_usd $5k) -> blocked
    pe1, mgr1, _, _ = _make_manager(
        tmp_path / "gross",
        initial_capital=100_000.0,
        risk_config=PortfolioRiskConfig(
            target_ann_vol=0.50,
            max_leverage=0.60,
            max_net_exposure=0.60,
            max_single_weight=0.50,
            max_sector_weight=0.50,
        ),
        macro_parquet_path=macro_pq,
    )
    pe1.execute_trade("SPY", "Equities", "BUY", quantity=580.0, price=100.0, queue_if_closed=False)
    mgr1.update_config(
        AutoPilotConfig(
            enabled=True,
            allow_after_hours_paper=True,
            auto_deploy_cash=True,
            enforce_day_trader_skill=False,
            enable_ai_committee_gate=False,
            enable_news_due_diligence=False,
            enable_news_discovery=False,
            enable_dynamic_watchlist=False,
            enable_vol_adjusted_limits=False,
            max_deploy_equity_pct=0.20,
            cash_reserve_usd=5_000.0,
            min_deploy_buffer_usd=2_000.0,
            min_order_usd=5_000.0,
        )
    )
    nvda_df = _make_ohlcv(90, start=100.0, drift=0.010, vol=0.008, seed=7)
    res_gross = mgr1.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"SPY": 100.0, "NVDA": float(nvda_df["Close"].iloc[-1])},
        intraday_ohlcv_override={"SPY": nvda_df, "NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
        long_candidates=["NVDA"],
        short_candidates=[],
    )
    gross_blocks = [a for a in res_gross["actions_taken"] if a.get("action") == "PORTFOLIO_RISK_BLOCK_PORTFOLIO_GROSS_EXPOSURE_CAP"]
    assert len(gross_blocks) == 1
    assert gross_blocks[0]["symbol"] == "NVDA"

    # 2. Net exposure cap: gross cap 1.50x, net cap 0.50x; SPY is +0.48 -> LONG NVDA blocked by net cap, SHORT ENPH allowed (hedges net)
    pe2, mgr2, _, _ = _make_manager(
        tmp_path / "net",
        initial_capital=100_000.0,
        risk_config=PortfolioRiskConfig(
            target_ann_vol=0.50,
            max_leverage=1.50,
            max_net_exposure=0.50,
            max_single_weight=0.50,
            max_sector_weight=0.50,
        ),
        macro_parquet_path=macro_pq,
    )
    pe2.execute_trade("SPY", "Equities", "BUY", quantity=480.0, price=100.0, queue_if_closed=False)
    mgr2.update_config(
        AutoPilotConfig(
            enabled=True,
            allow_after_hours_paper=True,
            auto_deploy_cash=True,
            allow_short_auto_deploy=True,
            enforce_day_trader_skill=False,
            enable_ai_committee_gate=False,
            enable_news_due_diligence=False,
            enable_news_discovery=False,
            enable_dynamic_watchlist=False,
            enable_vol_adjusted_limits=False,
            max_deploy_equity_pct=0.15,
            max_new_entries_per_cycle=2,
            cash_reserve_usd=5_000.0,
            min_deploy_buffer_usd=2_000.0,
            min_order_usd=5_000.0,
        )
    )
    enph_df = _make_ohlcv(90, start=100.0, drift=-0.0025, vol=0.015, seed=2)
    res_net = mgr2.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={
            "SPY": 100.0,
            "NVDA": float(nvda_df["Close"].iloc[-1]),
            "ENPH": float(enph_df["Close"].iloc[-1]),
        },
        intraday_ohlcv_override={"SPY": nvda_df, "NVDA": nvda_df, "ENPH": enph_df},
        daily_ohlcv_override={"NVDA": nvda_df, "ENPH": enph_df},
        long_candidates=["NVDA"],
        short_candidates=["ENPH"],
    )
    net_blocks = [a for a in res_net["actions_taken"] if a.get("action") == "PORTFOLIO_RISK_BLOCK_PORTFOLIO_NET_EXPOSURE_CAP"]
    short_opens = [a for a in res_net["actions_taken"] if a.get("action") == "OPEN_SHORT" and a.get("ok")]
    assert len(net_blocks) == 1 and net_blocks[0]["symbol"] == "NVDA"
    assert len(short_opens) == 1 and short_opens[0]["symbol"] == "ENPH"


def test_t1_macro_throttle_from_parquet_is_zero_lookahead_and_scales_sizing(tmp_path) -> None:
    macro_pq = tmp_path / "macro_daily.parquet"
    # t-1 (2026-12-22) is calm (VIX=12, T10Y2Y=+0.8); t (2026-12-23) is extreme crisis (VIX=75, T10Y2Y=-2.0)
    _write_macro_parquet(
        macro_pq,
        [
            {"date": pd.Timestamp("2026-12-22"), "DGS3MO": 4.0, "VIXCLS": 12.0, "T10Y2Y": 0.80},
            {"date": pd.Timestamp("2026-12-23"), "DGS3MO": 4.0, "VIXCLS": 75.0, "T10Y2Y": -2.00},
        ],
    )

    risk_cfg = PortfolioRiskConfig(
        target_ann_vol=0.50,
        max_leverage=1.0,
        max_net_exposure=1.0,
        max_single_weight=0.50,
        max_sector_weight=0.50,
    )
    _, mgr_calm, _, _ = _make_manager(
        tmp_path / "calm",
        initial_capital=200_000.0,
        risk_config=risk_cfg,
        macro_parquet_path=macro_pq,
    )
    cfg = AutoPilotConfig(
        enabled=True,
        allow_after_hours_paper=True,
        auto_deploy_cash=True,
        enforce_day_trader_skill=False,
        enable_ai_committee_gate=False,
        enable_news_due_diligence=False,
        enable_news_discovery=False,
        enable_dynamic_watchlist=False,
        enable_vol_adjusted_limits=False,
        max_deploy_equity_pct=0.20,
        cash_reserve_usd=10_000.0,
        min_deploy_buffer_usd=5_000.0,
        min_order_usd=1_000.0,
    )
    mgr_calm.update_config(cfg)

    nvda_df = _make_ohlcv(90, start=100.0, drift=0.010, vol=0.008, seed=21)
    nvda_px = float(nvda_df["Close"].iloc[-1])

    # Without now_et_override (or pinned on 2026-12-23), t row (2026-12-23) MUST NOT leak into t-1!
    res_calm = mgr_calm.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"NVDA": nvda_px},
        intraday_ohlcv_override={"NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
        long_candidates=["NVDA"],
        short_candidates=[],
    )
    tel_calm = res_calm["portfolio_risk_telemetry"]
    assert tel_calm["vix_t1"] == 12.0
    assert tel_calm["t10y2y_t1"] == 0.80
    assert tel_calm["macro_throttle"] > 0.90
    calm_open = [a for a in res_calm["actions_taken"] if a.get("action") == "OPEN_LONG" and a.get("ok")][0]

    # Now advance clock to 2026-12-24 so 2026-12-23 (VIX=75, T10Y2Y=-2.0) becomes t-1
    _, mgr_crisis, _, _ = _make_manager(
        tmp_path / "crisis",
        initial_capital=200_000.0,
        risk_config=risk_cfg,
        macro_parquet_path=macro_pq,
    )
    mgr_crisis.update_config(cfg)
    dec24 = datetime.datetime(2026, 12, 24, 10, 30, tzinfo=ZoneInfo("America/New_York"))
    res_crisis = mgr_crisis.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        now_et_override=dec24,
        quotes_override={"NVDA": nvda_px},
        intraday_ohlcv_override={"NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
        long_candidates=["NVDA"],
        short_candidates=[],
    )
    tel_crisis = res_crisis["portfolio_risk_telemetry"]
    assert tel_crisis["vix_t1"] == 75.0
    assert tel_crisis["t10y2y_t1"] == -2.0
    assert math.isclose(tel_crisis["macro_throttle"], 0.25, abs_tol=1e-6)
    assert math.isclose(tel_crisis["effective_exposure_cap"], 0.25, abs_tol=1e-4)

    crisis_open = [a for a in res_crisis["actions_taken"] if a.get("action") == "OPEN_LONG" and a.get("ok")][0]
    assert crisis_open["portfolio_risk"]["scaled"] is True
    # Crisis position size must be throttled to <= 30% of calm position size (0.25 / 0.94 ~ 0.266)
    assert crisis_open["qty"] <= calm_open["qty"] * 0.30


def test_drawdown_circuit_breaker_halts_entries_but_preserves_exits(tmp_path) -> None:
    macro_pq = tmp_path / "macro_daily.parquet"
    _write_macro_parquet(
        macro_pq,
        [
            {"date": pd.Timestamp("2026-12-22"), "DGS3MO": 4.0, "VIXCLS": 12.0, "T10Y2Y": 0.80},
            {"date": pd.Timestamp("2026-12-23"), "DGS3MO": 4.0, "VIXCLS": 12.0, "T10Y2Y": 0.80},
        ],
    )

    # 1. Daily loss limit (-3.0%) tripped by -4.5% portfolio drawdown: ENPH exit STILL executes, NVDA entry HALTED
    pe1, mgr1, blocked1, _ = _make_manager(
        tmp_path / "daily_cb",
        initial_capital=100_000.0,
        risk_config=PortfolioRiskConfig(daily_loss_limit=-0.03, max_trailing_dd=-0.12),
        desk_v2_config=DeskV2Config(
            intraday_drawdown_halt_pct=0.20,  # Keep RiskBudgetEngine's realized halt disabled so PortfolioRiskEngine drives CB
            enable_vol_targeted_sizing=False,
            enable_sector_beta_caps=False,
            enable_macro_regime_gate=False,
        ),
        macro_parquet_path=macro_pq,
    )
    pe1.execute_trade("ENPH", "Equities", "BUY", quantity=250.0, price=100.0, queue_if_closed=False)
    mgr1.update_config(
        AutoPilotConfig(
            enabled=True,
            allow_after_hours_paper=True,
            auto_deploy_cash=True,
            equity_stop_loss_pct=12.0,
            enforce_day_trader_skill=False,
            enable_ai_committee_gate=False,
            enable_news_due_diligence=False,
            enable_news_discovery=False,
            enable_dynamic_watchlist=False,
            cash_reserve_usd=5_000.0,
            min_deploy_buffer_usd=2_000.0,
            min_order_usd=1_000.0,
        )
    )
    nvda_df = _make_ohlcv(90, start=100.0, drift=0.010, vol=0.008, seed=99)
    enph_df = _make_ohlcv(60, start=100.0, drift=-0.005, vol=0.008, seed=5)

    # ENPH drops -18% -> -$4,500 on $100k (-4.5% portfolio equity <= -3.0% daily_loss_limit)
    res_cb = mgr1.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"ENPH": 82.0, "NVDA": float(nvda_df["Close"].iloc[-1])},
        intraday_ohlcv_override={"ENPH": enph_df, "NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
        long_candidates=["NVDA"],
        short_candidates=[],
    )
    assert res_cb["circuit_breaker_tripped"] is True
    assert res_cb["portfolio_risk_telemetry"]["drawdown_circuit_breaker"]["triggered"] is True
    assert "DAILY_LOSS_LIMIT" in res_cb["portfolio_risk_telemetry"]["drawdown_circuit_breaker"]["reason"]

    closes = [a for a in res_cb["actions_taken"] if a.get("action") == "CLOSE" and a.get("symbol") == "ENPH"]
    halts = [a for a in res_cb["actions_taken"] if a.get("action") == "PORTFOLIO_CIRCUIT_BREAKER_HALT"]
    opens = [a for a in res_cb["actions_taken"] if str(a.get("action", "")).startswith("OPEN_")]
    assert len(closes) == 1 and closes[0]["ok"] is True
    assert len(halts) == 1 and halts[0]["ok"] is False
    assert opens == []

    blocked_lines = [json.loads(line) for line in blocked1.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("rule") == "PORTFOLIO_DRAWDOWN_CIRCUIT_BREAKER" for r in blocked_lines)

    # 2. Trailing drawdown (-12.0%) from persisted multi-day equity curve (only -1% on latest day)
    _, mgr2, _, state_path2 = _make_manager(
        tmp_path / "trailing_cb",
        initial_capital=100_000.0,
        risk_config=PortfolioRiskConfig(daily_loss_limit=-0.03, max_trailing_dd=-0.12),
        macro_parquet_path=macro_pq,
    )
    mgr2.update_config(
        AutoPilotConfig(
            enabled=True,
            allow_after_hours_paper=True,
            auto_deploy_cash=True,
            enforce_day_trader_skill=False,
            enable_ai_committee_gate=False,
            enable_news_due_diligence=False,
            enable_news_discovery=False,
            enable_dynamic_watchlist=False,
            cash_reserve_usd=5_000.0,
            min_deploy_buffer_usd=2_000.0,
            min_order_usd=1_000.0,
        )
    )
    # Seed state with prior peak of $115,000, yesterday $101,000, today equity is $100,000 (-13.04% trailing DD, -0.99% 1d)
    st2 = load_auto_pilot_state(str(state_path2))
    st2["daily_equity_history"] = {
        "2026-12-21": 100_000.0,
        "2026-12-22": 115_000.0,
        "2026-12-23": 101_000.0,
    }
    st2["peak_equity"] = 115_000.0
    save_auto_pilot_state(st2, str(state_path2))

    dec24 = datetime.datetime(2026, 12, 24, 10, 30, tzinfo=ZoneInfo("America/New_York"))
    res_trail = mgr2.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        now_et_override=dec24,
        quotes_override={"NVDA": float(nvda_df["Close"].iloc[-1])},
        intraday_ohlcv_override={"NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
        long_candidates=["NVDA"],
        short_candidates=[],
    )
    assert res_trail["circuit_breaker_tripped"] is True
    cb_info = res_trail["portfolio_risk_telemetry"]["drawdown_circuit_breaker"]
    assert cb_info["triggered"] is True
    assert "MAX_TRAILING_DRAWDOWN" in cb_info["reason"]
    assert any(a.get("action") == "PORTFOLIO_CIRCUIT_BREAKER_HALT" for a in res_trail["actions_taken"])


def test_fast_tick_enforces_portfolio_risk_gate_and_persists_equity_history(tmp_path) -> None:
    macro_pq = tmp_path / "macro_daily.parquet"
    _write_macro_parquet(
        macro_pq,
        [
            {"date": pd.Timestamp("2026-12-22"), "DGS3MO": 4.0, "VIXCLS": 55.0, "T10Y2Y": -1.20},
            {"date": pd.Timestamp("2026-12-23"), "DGS3MO": 4.0, "VIXCLS": 12.0, "T10Y2Y": 0.80},
        ],
    )
    pe, mgr, _, state_path = _make_manager(
        tmp_path,
        initial_capital=250_000.0,
        risk_config=PortfolioRiskConfig(
            target_ann_vol=0.35,
            max_leverage=1.0,
            max_net_exposure=1.0,
            max_single_weight=0.50,
            max_sector_weight=0.50,
        ),
        macro_parquet_path=macro_pq,
    )
    mgr.update_config(
        AutoPilotConfig(
            enabled=True,
            allow_after_hours_paper=True,
            auto_deploy_cash=True,
            enable_mc_decision_engine=True,
            mc_fast_tick_invest=True,
            enforce_day_trader_skill=False,
            enable_ai_committee_gate=False,
            enable_news_due_diligence=False,
            enable_news_discovery=False,
            enable_dynamic_watchlist=False,
            enable_vol_adjusted_limits=False,
            max_deploy_equity_pct=0.20,
            cash_reserve_usd=10_000.0,
            min_deploy_buffer_usd=5_000.0,
            min_order_usd=1_000.0,
        )
    )
    bull_df = _make_ohlcv(90, start=100.0, drift=0.009, vol=0.009, seed=101)
    mgr.scan_opportunities(
        long_candidates=["MU"],
        short_candidates=[],
        open_equity_symbols=set(),
        ohlcv_daily_map={"MU": bull_df},
    )

    # Pre-deploy 26% in SPY; t-1 macro throttle is ~0.25 -> effective_gross_cap = 0.25 -> MU blocked on fast tick
    pe.execute_trade("SPY", "Equities", "BUY", quantity=650.0, price=100.0, queue_if_closed=False)
    res_tick = mgr.run_fast_tick(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"SPY": 100.0, "MU": 145.0},
    )
    assert res_tick["mode"] == "FAST_TICK"
    assert res_tick["portfolio_risk_telemetry"]["vix_t1"] == 55.0
    assert res_tick["portfolio_risk_telemetry"]["macro_throttle"] <= 0.26
    assert any(a.get("action") == "PORTFOLIO_RISK_BLOCK_PORTFOLIO_GROSS_EXPOSURE_CAP" for a in res_tick["actions_taken"])
    assert not [a for a in res_tick["actions_taken"] if a.get("action") == "OPEN_LONG" and a.get("ok")]

    saved_state = load_auto_pilot_state(str(state_path))
    assert saved_state.get("daily_equity_history")
    assert saved_state.get("peak_equity", 0.0) >= 250_000.0


def test_leveraged_batch_deploy_uses_realized_vol_without_gs_quant(tmp_path, monkeypatch):
    """Ensure CI environments without gs_quant do not inflate position vol via ATR proxy."""
    from unittest.mock import patch

    import tools.auto_portfolio_manager as apm_mod

    apm_mod._LAST_SIGNAL_CACHE.clear()
    pf = tmp_path / "no_gs_pf.json"
    cfg_path = tmp_path / "no_gs_cfg.json"
    state_path = tmp_path / "no_gs_state.json"
    log_path = tmp_path / "no_gs_log.jsonl"
    macro_pq = tmp_path / "macro.parquet"
    _write_macro_parquet(
        macro_pq,
        [
            {"date": "2026-12-23", "VIXCLS": 15.0, "T10Y2Y": 0.5, "DGS3MO": 4.2},
            {"date": "2026-12-24", "VIXCLS": 15.0, "T10Y2Y": 0.5, "DGS3MO": 4.2},
        ],
    )

    pe = PaperTradingEngine(portfolio_file=str(pf), initial_capital=500_000.0, enforce_journal_gate=False)
    ok0, _, _ = pe.execute_trade("SPY", "Equities", "BUY", quantity=920.0, price=500.0)
    assert ok0 is True

    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(cfg_path),
        state_path=str(state_path),
        log_path=str(log_path),
        macro_parquet_path=macro_pq,
    )
    mgr.update_config(
        AutoPilotConfig(
            enabled=True,
            allow_after_hours_paper=True,
            auto_deploy_cash=True,
            enable_day_trading_mode=True,
            enable_leveraged_etfs=True,
            max_leverage_ratio=2.5,
            max_new_entries_per_cycle=2,
            enforce_day_trader_skill=True,
            day_trader_min_rr=1.5,
            intraday_stop_loss_pct=4.0,
            intraday_take_profit_pct=10.0,
            cash_reserve_usd=25_000.0,
            min_deploy_buffer_usd=10_000.0,
            max_deploy_equity_pct=0.12,
        )
    )
    bull_tqqq = _make_ohlcv(90, start=40.0, drift=0.008, vol=0.007, seed=31)
    bull_soxl = _make_ohlcv(90, start=35.0, drift=0.006, vol=0.008, seed=11)
    with patch.object(mgr.gs_quant, "is_available", return_value=False):
        res = mgr.run_cycle(
            execute_trades=True,
            force_after_hours=True,
            quotes_override={
                "SPY": 500.0,
                "TQQQ": float(bull_tqqq["Close"].iloc[-1]),
                "SOXL": float(bull_soxl["Close"].iloc[-1]),
            },
            intraday_ohlcv_override={"SPY": bull_tqqq, "TQQQ": bull_tqqq, "SOXL": bull_soxl},
            daily_ohlcv_override={"TQQQ": bull_tqqq, "SOXL": bull_soxl},
        )
    opens = [a for a in res["actions_taken"] if a.get("action") == "OPEN_LONG" and a.get("ok")]
    assert len(opens) == 2
