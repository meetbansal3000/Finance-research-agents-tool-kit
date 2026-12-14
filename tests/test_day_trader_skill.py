from __future__ import annotations

import datetime
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from tools.alpaca_committee_investor import ALPACA_PAPER_URL, AlpacaCommitteeInvestor
from tools.auto_portfolio_manager import AutoPilotConfig, AutoPortfolioManager
from tools.broker_client import AlpacaBrokerClient
from tools.day_trader_skill import DayTraderSkillBridge
from tools.paper_trading import PaperTradingEngine


def _make_ohlcv(n: int = 90, start: float = 100.0, drift: float = 0.008, vol: float = 0.008, seed: int = 99) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.date_range(end=pd.Timestamp.today(), periods=n, freq="B")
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
            "Volume": np.full(n, 2_500_000.0),
        },
        index=dates,
    )


def test_day_trader_skill_bridge_available_and_knowledge():
    bridge = DayTraderSkillBridge()
    assert bridge.is_available() is True
    summary = bridge.get_skill_knowledge_summary()
    assert len(summary["modules_present"]) == 11
    assert "trader-risk" in summary["modules_present"]
    assert "trader-timemachine" in summary["modules_present"]


def test_day_trader_skill_plan_and_size_pass_and_rr_block():
    bridge = DayTraderSkillBridge()

    res_pass = bridge.plan_and_size_trade(
        symbol="NVDA",
        entry_price=150.0,
        stop_loss_price=135.0,
        take_profit_price=180.0,
        equity_usd=100_000.0,
        cash_usd=100_000.0,
        side="BUY",
        min_reward_risk=1.5,
    )
    assert res_pass["passed"] is True
    assert res_pass["status"] == "PASS"
    assert res_pass["reward_risk_ratio"] == 2.0
    assert res_pass["recommended_shares"] > 0

    res_block = bridge.plan_and_size_trade(
        symbol="NVDA",
        entry_price=150.0,
        stop_loss_price=135.0,
        take_profit_price=160.0,  # R:R = 0.67 < 1.5
        equity_usd=100_000.0,
        cash_usd=100_000.0,
        side="BUY",
        min_reward_risk=1.5,
    )
    assert res_block["passed"] is False
    assert res_block["status"] == "BLOCK"
    assert any("reward" in r.lower() or "r:r" in r.lower() for r in res_block["reasons"])


def test_auto_pilot_enforces_day_trader_skill_gate(tmp_path):
    pf = tmp_path / "portfolio.json"
    cfg_path = tmp_path / "ap_config.json"
    state_path = tmp_path / "ap_state.json"
    log_path = tmp_path / "ap_log.jsonl"

    pe = PaperTradingEngine(portfolio_file=str(pf), initial_capital=250_000.0, enforce_journal_gate=False)
    mgr = AutoPortfolioManager(engine=pe, config_path=str(cfg_path), state_path=str(state_path), log_path=str(log_path))

    nvda_df = _make_ohlcv(90, start=100.0, drift=0.010, vol=0.008, seed=99)
    spot = float(nvda_df["Close"].iloc[-1])

    # 1. Poor R:R (10% TP / 12% SL = 0.83 < 1.5) must be BLOCKED by day-trader-skill
    mgr.update_config(AutoPilotConfig(
        enabled=True,
        allow_after_hours_paper=True,
        auto_deploy_cash=True,
        enforce_day_trader_skill=True,
        day_trader_min_rr=1.5,
        equity_stop_loss_pct=12.0,
        equity_take_profit_pct=10.0,
        cash_reserve_usd=50_000.0,
        min_deploy_buffer_usd=25_000.0,
    ))
    res_block = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"NVDA": spot},
        intraday_ohlcv_override={"NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
    )
    blocks = [a for a in res_block["actions_taken"] if a["action"] == "DAY_TRADER_SKILL_BLOCK"]
    assert len(blocks) == 1
    assert blocks[0]["ok"] is False
    assert len(pe.load_portfolio()["positions"]) == 0

    # 2. Valid R:R (30% TP / 12% SL = 2.5 >= 1.5) passes & executes
    mgr.update_config(AutoPilotConfig(
        enabled=True,
        allow_after_hours_paper=True,
        auto_deploy_cash=True,
        enforce_day_trader_skill=True,
        day_trader_min_rr=1.5,
        equity_stop_loss_pct=12.0,
        equity_take_profit_pct=30.0,
        cash_reserve_usd=50_000.0,
        min_deploy_buffer_usd=25_000.0,
    ))
    res_pass = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"NVDA": spot},
        intraday_ohlcv_override={"NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
    )
    opens = [a for a in res_pass["actions_taken"] if a["action"] == "OPEN_LONG" and a["symbol"] == "NVDA"]
    assert len(opens) == 1
    assert opens[0]["ok"] is True
    assert opens[0]["day_trader_skill"]["status"] == "PASS"


def test_alpaca_committee_enforces_day_trader_skill():
    broker = MagicMock(spec=AlpacaBrokerClient)
    broker.is_paper = True
    broker.base_url = ALPACA_PAPER_URL
    broker.is_configured = True
    broker.get_orders.return_value = []
    broker.get_account.return_value = {"status": "ACTIVE", "equity": "100000.0", "cash": "100000.0"}
    broker.submit_order.return_value = (True, "Submitted", {"id": "ord-1", "status": "accepted", "provenance_ledger_id": "LEDGER_1"})

    common_kwargs = dict(
        candidate_tickers=["MU"],
        dossier_overrides={"MU": {"audit_status": "PASS", "spot_price": 150.0, "dcf_fair_value": 250.0, "skeptic_verdict": "ROBUST"}},
        screener_rows={"MU": {"status": "OK", "conviction_score": 85, "stance": "High-Conviction Buy"}},
        cov_matrix=np.array([[0.04]], dtype=float),
        expected_returns_map={"MU": 0.30},
        dry_run=False,
    )

    # Poor R:R (0.8 < 1.5) blocked by DayTraderSkill gate
    inv_block = AlpacaCommitteeInvestor(
        budget_usd=100_000.0,
        take_profit_pct=0.08,
        stop_loss_pct=0.10,
        enforce_day_trader_skill=True,
        day_trader_min_rr=1.5,
        broker_client=broker,
    )
    rep_block = inv_block.run_committee_rebalance(**common_kwargs)
    assert "MU" in rep_block.rejected_tickers
    assert "DayTraderSkill BLOCK" in rep_block.rejected_tickers["MU"]
    assert broker.submit_order.call_count == 0

    # Valid R:R (2.0 >= 1.5) passes and submits bracket order
    inv_pass = AlpacaCommitteeInvestor(
        budget_usd=100_000.0,
        take_profit_pct=0.20,
        stop_loss_pct=0.10,
        enforce_day_trader_skill=True,
        day_trader_min_rr=1.5,
        broker_client=broker,
    )
    rep_pass = inv_pass.run_committee_rebalance(**common_kwargs)
    assert rep_pass.status == "EXECUTED"
    assert len(rep_pass.order_plans) == 1
    assert rep_pass.order_plans[0]["day_trader_status"] == "PASS"
    assert rep_pass.order_plans[0]["reward_risk_ratio"] == 2.0
    assert broker.submit_order.call_count == 1


def test_day_trader_skill_preserves_true_equity_and_separates_options():
    bridge = DayTraderSkillBridge()
    positions = [
        {
            "symbol": "MU",
            "asset_class": "Equities",
            "quantity": 260.0,
            "current_price": 730.0,
            "market_value": 189_800.0,
        },
        {
            "symbol": "NVDA",
            "asset_class": "Equities",
            "quantity": 4000.0,
            "current_price": 150.0,
            "market_value": 600_000.0,
        },
        {
            "symbol": "MSFT",
            "contract_symbol": "MSFT270219C00500000",
            "asset_class": "Options",
            "quantity": 12.0,
            "current_price": 18.7,
            "market_value": 22_440.0,
            "multiplier": 100.0,
        },
    ]
    res = bridge.plan_and_size_trade(
        symbol="MSFT",
        entry_price=472.0,
        stop_loss_price=415.0,
        take_profit_price=613.0,
        equity_usd=1_020_000.0,
        cash_usd=207_760.0,
        side="BUY",
        max_risk_per_trade_pct=2.0,
        max_position_pct=20.0,
        min_reward_risk=1.5,
        existing_positions=positions,
    )
    assert res["passed"] is True
    assert res["status"] == "PASS"
    assert res["recommended_shares"] > 0


def test_solid_reasoning_gate_rejects_downtrend_and_allows_conditional_bypass(tmp_path, monkeypatch):
    from tools.auto_portfolio_manager import audit_candidate_reasoning

    cfg = AutoPilotConfig(
        enabled=True,
        allow_after_hours_paper=True,
        auto_deploy_cash=True,
        enforce_day_trader_skill=True,
        allow_solid_reasoning_bypass=True,
        day_trader_min_rr=1.5,
        equity_stop_loss_pct=12.0,
        equity_take_profit_pct=30.0,
        cash_reserve_usd=50_000.0,
        min_deploy_buffer_usd=25_000.0,
    )

    # 1. Falling knife MSFT with positive backward MC_BUY must be rejected by reasoning audit
    bad_op = {
        "ticker": "MSFT",
        "bias": "LONG",
        "already_open": False,
        "trend": "DOWNTREND",
        "momentum_score": 0,
        "rsi14": 22.5,
        "mc_verdict": "MC_BUY",
        "mc_prob_profit_pct": 54.8,
        "mc_expected_return_pct": 2.61,
        "mc_expected_pnl_usd": 1306.0,
        "mc_sharpe_est": 0.238,
    }
    bad_audit = audit_candidate_reasoning(
        bad_op,
        cfg,
        ai_committee={
            "portfolio_stance": "DEFENSIVE",
            "position_verdicts": {"MSFT": {"action": "TIGHTEN_STOP", "confidence": 85}},
            "candidate_verdicts": {},
        },
    )
    assert bad_audit["eligible"] is False
    assert bad_audit["solid_for_bypass"] is False
    assert any("DOWNTREND" in f for f in bad_audit["failures"])

    # 2. Solid bullish breakout setup blocked by non-core window/duplicate edge case can bypass
    pf = tmp_path / "portfolio.json"
    cfg_path = tmp_path / "ap_config.json"
    state_path = tmp_path / "ap_state.json"
    log_path = tmp_path / "ap_log.jsonl"

    pe = PaperTradingEngine(portfolio_file=str(pf), initial_capital=500_000.0, enforce_journal_gate=False)
    mgr = AutoPortfolioManager(engine=pe, config_path=str(cfg_path), state_path=str(state_path), log_path=str(log_path))
    mgr.update_config(cfg)

    bull_df = _make_ohlcv(90, start=100.0, drift=0.004, vol=0.010, seed=12)
    spot = float(bull_df["Close"].iloc[-1])

    monkeypatch.setattr(
        DayTraderSkillBridge,
        "plan_and_size_trade",
        lambda self, **kw: {
            "available": True,
            "passed": False,
            "status": "BLOCK",
            "reasons": ["window: synthetic edge block"],
            "warnings": [],
            "recommended_shares": 100,
            "reward_risk_ratio": 2.5,
            "max_loss_usd": 5000.0,
        },
    )
    res_bypass = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"XBI": spot},
        intraday_ohlcv_override={"XBI": bull_df},
        daily_ohlcv_override={"XBI": bull_df},
    )
    opens = [a for a in res_bypass["actions_taken"] if a["action"] == "OPEN_LONG" and a["symbol"] == "XBI"]
    assert len(opens) == 1
    assert opens[0]["ok"] is True
    assert opens[0]["day_trader_skill"]["status"] == "BYPASSED_SOLID_REASONING"
    assert opens[0]["day_trader_skill"]["bypass_applied"] is True


def test_day_trader_skill_no_legacy_local_path_and_margin_warning(caplog, monkeypatch):
    import tools.day_trader_skill as dts

    assert not hasattr(dts, "_LEGACY_LOCAL_SKILL_DIR")
    monkeypatch.delenv("DAY_TRADER_SKILL_DIR", raising=False)
    assert dts._resolve_skill_dir() == dts.VENDORED_DAY_TRADER_SKILL_DIR

    bridge = DayTraderSkillBridge()
    with caplog.at_level("WARNING", logger="tools.day_trader_skill"):
        res_margin = bridge.plan_and_size_trade(
            symbol="NVDA",
            entry_price=150.0,
            stop_loss_price=135.0,
            take_profit_price=180.0,
            equity_usd=100_000.0,
            cash_usd=500.0,
            side="BUY",
            min_reward_risk=1.5,
            allow_margin=True,
            buying_power_usd=100_000.0,
        )
    assert res_margin["passed"] is True
    assert len(res_margin["reasons"]) == 0
    assert any("Margin buying power utilized" in w for w in res_margin["warnings"])
    assert any("Margin buying power utilized" in rec.message for rec in caplog.records)


