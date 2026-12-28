"""
tests/test_auto_portfolio_manager.py
Unit tests for tools/auto_portfolio_manager.py:
- Technical indicator & chart signal calculation
- Hard stop-loss, take-profit, trailing profit-lock, overbought RSI lock, options DTE cliff
- End-to-end run_cycle execution with isolated PaperTradingEngine and synthetic OHLCV
"""

from __future__ import annotations

import datetime
import numpy as np
import pandas as pd
import pytest

from tools.auto_portfolio_manager import (
    AutoPilotConfig,
    AutoPortfolioManager,
    compute_technical_indicators,
    evaluate_position_risk_and_chart,
    summarize_chart_signal,
)
from tools.paper_trading import PaperTradingEngine


def _make_ohlcv(n: int = 80, start: float = 100.0, drift: float = 0.004, vol: float = 0.01, seed: int = 7) -> pd.DataFrame:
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


def test_technical_indicators_and_signal():
    df = _make_ohlcv(80, start=100.0, drift=0.008, vol=0.006, seed=11)
    ind = compute_technical_indicators(df)
    for col in ("EMA9", "EMA21", "BB_UPPER", "BB_LOWER", "RSI14", "MACD_HIST", "ATR14", "VWAP20"):
        assert col in ind.columns

    sig = summarize_chart_signal(ind, "NVDA")
    assert sig["available"] is True
    assert sig["trend"] in ("UPTREND", "BULLISH_BREAKOUT")
    assert sig["momentum_score"] >= 60
    assert sig["rsi14"] > 50.0


def test_trailing_profit_lock_and_stop_loss():
    cfg = AutoPilotConfig(
        equity_stop_loss_pct=12.0,
        equity_take_profit_pct=30.0,
        trailing_activation_pct=12.0,
        trailing_drawdown_pct=4.5,
        enable_trailing_stop=True,
    )
    hwm = {"POS_1": 18.0}
    sig = {"rsi14": 62.0, "trend": "CONSOLIDATION", "macd_hist": -0.1, "ema9": 112.0, "ema21": 110.0}

    # Position peaked at +18%, pulled back to +12.5% (5.5% drop > 4.5% threshold) -> TRAILING_LOCK
    pos_trail = {
        "position_id": "POS_1",
        "symbol": "MU",
        "asset_class": "Equities",
        "side": "BUY",
        "quantity": 100.0,
        "entry_price": 100.0,
        "current_price": 112.5,
        "unrealized_pnl": 1250.0,
        "unrealized_pnl_pct": 12.5,
    }
    ev_trail = evaluate_position_risk_and_chart(pos_trail, sig, cfg, hwm)
    assert ev_trail["should_close"] is True
    assert ev_trail["trigger_type"] == "TRAILING_LOCK"
    assert ev_trail["peak_pnl_pct"] == 18.0

    # Hard stop-loss at -13%
    pos_stop = {
        "position_id": "POS_2",
        "symbol": "ENPH",
        "asset_class": "Equities",
        "side": "BUY",
        "quantity": 50.0,
        "entry_price": 100.0,
        "current_price": 87.0,
        "unrealized_pnl": -650.0,
        "unrealized_pnl_pct": -13.0,
    }
    ev_stop = evaluate_position_risk_and_chart(pos_stop, sig, cfg, hwm)
    assert ev_stop["should_close"] is True
    assert ev_stop["trigger_type"] == "STOP_LOSS"


def test_overbought_and_options_theta_cliff():
    cfg = AutoPilotConfig(overbought_pnl_pct=18.0, overbought_rsi=78.0, options_dte_exit=10)
    hwm = {}

    pos_ob = {
        "position_id": "POS_OB",
        "symbol": "APP",
        "asset_class": "Equities",
        "side": "BUY",
        "quantity": 10.0,
        "entry_price": 100.0,
        "current_price": 122.0,
        "unrealized_pnl": 220.0,
        "unrealized_pnl_pct": 22.0,
    }
    ev_ob = evaluate_position_risk_and_chart(pos_ob, {"rsi14": 81.5, "trend": "BULLISH_BREAKOUT"}, cfg, hwm)
    assert ev_ob["should_close"] is True
    assert ev_ob["trigger_type"] == "OVERBOUGHT_LOCK"

    soon_exp = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
    pos_opt = {
        "position_id": "POS_OPT",
        "symbol": "NVDA",
        "asset_class": "Options",
        "side": "BUY",
        "quantity": 2.0,
        "entry_price": 5.0,
        "current_price": 5.5,
        "unrealized_pnl": 100.0,
        "unrealized_pnl_pct": 10.0,
        "option_meta": {"expiration": soon_exp, "underlying": "NVDA", "option_type": "call", "strike": 150.0},
    }
    ev_opt = evaluate_position_risk_and_chart(pos_opt, {"rsi14": 55.0}, cfg, hwm)
    assert ev_opt["should_close"] is True
    assert ev_opt["trigger_type"] == "THETA_CLIFF"


def test_run_cycle_enforces_stop_and_deploys_cash(tmp_path):
    pf = tmp_path / "portfolio.json"
    cfg_path = tmp_path / "ap_config.json"
    state_path = tmp_path / "ap_state.json"
    log_path = tmp_path / "ap_log.jsonl"

    pe = PaperTradingEngine(portfolio_file=str(pf), initial_capital=200_000.0, enforce_journal_gate=False)
    ok, _, pos = pe.execute_trade(
        symbol="ENPH",
        asset_class="Equities",
        side="BUY",
        quantity=200.0,
        price=100.0,
        strategy_type="Test Position",
    )
    assert ok is True

    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(cfg_path),
        state_path=str(state_path),
        log_path=str(log_path),
    )
    mgr.update_config(AutoPilotConfig(
        enabled=True,
        allow_after_hours_paper=True,
        auto_deploy_cash=True,
        cash_reserve_usd=50_000.0,
        min_deploy_buffer_usd=25_000.0,
    ))

    # Build strong upward-skewed series for NVDA so AlgoOpportunityScanner approves it
    nvda_df = _make_ohlcv(90, start=100.0, drift=0.010, vol=0.008, seed=99)
    enph_df = _make_ohlcv(60, start=100.0, drift=-0.005, vol=0.010, seed=5)

    res = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"ENPH": 82.0, "NVDA": float(nvda_df["Close"].iloc[-1])},
        intraday_ohlcv_override={"ENPH": enph_df, "NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
    )

    # ENPH dropped -18% -> closed by STOP_LOSS; excess cash deployed into NVDA
    close_acts = [a for a in res["actions_taken"] if a["action"] == "CLOSE" and a["symbol"] == "ENPH"]
    assert len(close_acts) == 1
    assert close_acts[0]["ok"] is True

    open_acts = [a for a in res["actions_taken"] if a["action"] == "OPEN_LONG" and a["symbol"] == "NVDA"]
    assert len(open_acts) == 1
    assert open_acts[0]["ok"] is True

    # Cooldown skips immediate repeat cycle
    res_cd = mgr.run_cycle(execute_trades=True, force_after_hours=True, min_cooldown_seconds=60.0)
    assert res_cd.get("cooldown_skipped") is True


def test_fast_tick_enforces_stops_without_slow_scan(tmp_path):
    pf = tmp_path / "portfolio.json"
    cfg_path = tmp_path / "ap_config.json"
    state_path = tmp_path / "ap_state.json"
    log_path = tmp_path / "ap_log.jsonl"

    pe = PaperTradingEngine(portfolio_file=str(pf), initial_capital=100_000.0, enforce_journal_gate=False)
    ok, _, pos = pe.execute_trade(
        symbol="MU",
        asset_class="Equities",
        side="BUY",
        quantity=100.0,
        price=100.0,
        strategy_type="Fast Tick Test",
    )
    assert ok is True

    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(cfg_path),
        state_path=str(state_path),
        log_path=str(log_path),
    )
    mgr.update_config(AutoPilotConfig(enabled=True, allow_after_hours_paper=True, trailing_activation_pct=12.0, trailing_drawdown_pct=4.0))

    # Tick 1: Price rises +16% -> records high-water mark, keeps position open
    r1 = mgr.run_fast_tick(execute_trades=True, force_after_hours=True, quotes_override={"MU": 116.0})
    assert r1["mode"] == "FAST_TICK"
    assert r1["actions_taken"] == []
    assert r1["evaluations"][0]["peak_pnl_pct"] == pytest.approx(16.0, abs=0.2)

    # Tick 2: Price pulls back to +10% (6% drop > 4% trailing drawdown) -> immediate TRAILING_LOCK close
    r2 = mgr.run_fast_tick(execute_trades=True, force_after_hours=True, quotes_override={"MU": 110.0})
    assert len(r2["actions_taken"]) == 1
    assert r2["actions_taken"][0]["action"] == "CLOSE"
    assert r2["actions_taken"][0]["trigger_type"] == "TRAILING_LOCK"
    assert r2["open_positions"] == 0


def test_build_fast_mtm_quotes_reprices_options_via_bsm():
    soon_exp = (datetime.date.today() + datetime.timedelta(days=45)).isoformat()
    positions = [
        {"position_id": "EQ1", "symbol": "NVDA", "asset_class": "Equities", "entry_price": 150.0, "current_price": 150.0},
        {
            "position_id": "OPT1",
            "symbol": "NVDA",
            "asset_class": "Options",
            "entry_price": 5.0,
            "current_price": 5.0,
            "option_meta": {
                "underlying": "NVDA",
                "expiration": soon_exp,
                "option_type": "call",
                "strike": 150.0,
                "volatility": 0.40,
                "risk_free_rate": 0.045,
            },
        },
    ]
    quotes = AutoPortfolioManager._build_fast_mtm_quotes(positions, spot_prices={"NVDA": 160.0}, option_chain_ttl=0.0)
    assert quotes["NVDA"] == 160.0
    # Option must be repriced cleanly (around $15-$18, NEVER contaminated with $160 equity spot)
    assert 5.0 < quotes["OPT1"] < 35.0


def test_daemon_iteration_writes_heartbeat(tmp_path, monkeypatch):
    from scripts.fast_risk_daemon import run_daemon_iteration

    pf = tmp_path / "portfolio.json"
    cfg_path = tmp_path / "ap_config.json"
    state_path = tmp_path / "ap_state.json"
    log_path = tmp_path / "ap_log.jsonl"
    status_path = tmp_path / "daemon_status.json"

    pe = PaperTradingEngine(portfolio_file=str(pf), initial_capital=100_000.0, enforce_journal_gate=False)
    mgr = AutoPortfolioManager(engine=pe, config_path=str(cfg_path), state_path=str(state_path), log_path=str(log_path))
    mgr.update_config(AutoPilotConfig(enabled=False, slow_scan_seconds=60))

    monkeypatch.setattr(mgr, "run_fast_tick", lambda **kw: {"timestamp_et": "2026-11-28T16:00:00-05:00", "market_open": False, "execution_enabled": False, "latency_ms": 180.0, "total_equity": 100000.0, "cash_balance": 100000.0, "unrealized_pnl": 0.0, "realized_pnl": 0.0, "open_positions": 0, "actions_taken": []})
    monkeypatch.setattr(mgr, "run_slow_scan", lambda **kw: {"timestamp_et": "2026-11-28T16:00:00-05:00", "market_open": False, "execution_enabled": False, "latency_ms": 950.0, "total_equity": 100000.0, "cash_balance": 100000.0, "unrealized_pnl": 0.0, "realized_pnl": 0.0, "open_positions": 0, "actions_taken": []})

    step1 = run_daemon_iteration(mgr, last_slow_ts=0.0, ticks_count=0, started_at="2026-11-28T21:00:00Z", status_path=str(status_path), force_slow=True)
    assert step1["status"]["mode"] == "SLOW_SCAN"
    assert step1["status"]["ticks"] == 1

    step2 = run_daemon_iteration(mgr, last_slow_ts=step1["last_slow_ts"], ticks_count=step1["ticks"], started_at="2026-11-28T21:00:00Z", status_path=str(status_path), force_slow=False)
    assert step2["status"]["mode"] == "FAST_TICK"
    assert step2["status"]["ticks"] == 2
    assert status_path.is_file()


def test_ai_committee_quant_and_veto_gate(tmp_path, monkeypatch):
    from tools.ai_portfolio_committee import AIPortfolioCommittee, save_ai_committee_cache

    pf = tmp_path / "portfolio.json"
    cfg_path = tmp_path / "ap_config.json"
    state_path = tmp_path / "ap_state.json"
    log_path = tmp_path / "ap_log.jsonl"
    ai_cache = tmp_path / "ai_cache.json"

    pe = PaperTradingEngine(portfolio_file=str(pf), initial_capital=200_000.0, enforce_journal_gate=False)
    soon_exp = (datetime.date.today() + datetime.timedelta(days=45)).isoformat()
    pe.execute_trade(
        symbol="NVDA",
        asset_class="Options",
        side="BUY",
        quantity=2.0,
        price=5.0,
        strategy_type="Long Call",
        multiplier=100.0,
        option_meta={"underlying": "NVDA", "expiration": soon_exp, "option_type": "call", "strike": 150.0, "volatility": 0.40, "risk_free_rate": 0.045},
    )

    comm = AIPortfolioCommittee(cache_path=str(ai_cache), ttl_seconds=300.0)
    pf_state = pe.load_portfolio()
    q_sum = comm.evaluate_quant_agents(pf_state, spot_prices={"NVDA": 155.0})
    assert q_sum["var_report"]["var_99_dollar"] >= 0.0
    assert q_sum["options_summary"]["count"] == 1
    assert q_sum["options_summary"]["total_theta_daily_usd"] < 0.0

    # Test deterministic fallback when LLM returns empty
    monkeypatch.setattr(comm, "_call_fast_llm_json", lambda s, u: {})
    review = comm.run_llm_committee_review(
        evaluations=[{"symbol": "NVDA", "side": "BUY", "asset_class": "Options", "unrealized_pnl_pct": 10.0, "peak_pnl_pct": 10.0, "rsi14": 60.0, "trend": "UPTREND", "momentum_score": 70, "trigger_type": "HOLD"}],
        opportunities=[{"ticker": "MU", "spot_price": 100.0, "pop_cf_pct": 75.0, "expected_pnl_usd": 3500.0, "cf_var_99_pct": 2.5, "rsi14": 58.0, "trend": "UPTREND", "momentum_score": 72, "committee_verdict": "APPROVED", "already_open": False}],
        quant_summary=q_sum,
    )
    assert review["candidate_verdicts"]["MU"]["verdict"] == "BUY_CONFIRMED"

    # Now seed a VETO on NVDA and verify AutoPortfolioManager skips deploying into NVDA
    save_ai_committee_cache(
        {"updated_ts": 9999999999.0, "candidate_verdicts": {"NVDA": {"verdict": "VETO", "confidence": 90, "reason": "Test veto"}}},
        cache_path=str(ai_cache),
    )
    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(cfg_path),
        state_path=str(state_path),
        log_path=str(log_path),
        ai_cache_path=str(ai_cache),
    )
    mgr.update_config(AutoPilotConfig(enabled=True, allow_after_hours_paper=True, auto_deploy_cash=True, enable_ai_committee_gate=True, cash_reserve_usd=50_000.0, min_deploy_buffer_usd=25_000.0))

    nvda_df = _make_ohlcv(90, start=100.0, drift=0.010, vol=0.008, seed=99)
    res = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"NVDA": float(nvda_df["Close"].iloc[-1])},
        intraday_ohlcv_override={"NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
    )
    assert not [a for a in res["actions_taken"] if a["action"] == "OPEN_LONG" and a["symbol"] == "NVDA"]


def test_zero_latency_mc_batch_speed_and_verdicts():
    from tools.auto_portfolio_manager import run_zero_latency_mc_batch

    specs = [
        {"symbol": "BULL_A", "mu_daily": 0.0045, "sigma_daily": 0.012, "skewness": 0.25, "bias": "LONG"},
        {"symbol": "BEAR_LONG", "mu_daily": -0.0045, "sigma_daily": 0.015, "skewness": -0.35, "bias": "LONG"},
        {"symbol": "BEAR_SHORT", "mu_daily": -0.0045, "sigma_daily": 0.014, "skewness": -0.25, "bias": "SHORT"},
    ] + [
        {"symbol": f"SYM_{i}", "mu_daily": 0.001, "sigma_daily": 0.016, "skewness": 0.0, "bias": "LONG"}
        for i in range(7)
    ]

    # Warm the noise bank once, then benchmark repeated zero-allocation MC decisions
    run_zero_latency_mc_batch(specs, horizon_days=20, n_paths=2000)
    res, ms = run_zero_latency_mc_batch(specs, horizon_days=20, n_paths=2000)

    assert ms < 100.0
    assert res["BULL_A"]["mc_verdict"] in ("MC_STRONG_BUY", "MC_BUY")
    assert res["BULL_A"]["mc_expected_pnl_usd"] > 0
    assert res["BEAR_LONG"]["mc_verdict"] == "MC_REJECT_NEG_EV"
    assert res["BEAR_SHORT"]["mc_verdict"] in ("MC_STRONG_SHORT", "MC_SELL_SHORT")


def test_fast_tick_uses_zero_latency_mc_to_deploy_market_investment(tmp_path):

    pf = tmp_path / "portfolio.json"
    cfg_path = tmp_path / "ap_config.json"
    state_path = tmp_path / "ap_state.json"
    log_path = tmp_path / "ap_log.jsonl"

    pe = PaperTradingEngine(portfolio_file=str(pf), initial_capital=250_000.0, enforce_journal_gate=False)
    mgr = AutoPortfolioManager(engine=pe, config_path=str(cfg_path), state_path=str(state_path), log_path=str(log_path))
    mgr.update_config(AutoPilotConfig(
        enabled=True,
        allow_after_hours_paper=True,
        auto_deploy_cash=True,
        enable_mc_decision_engine=True,
        mc_fast_tick_invest=True,
        cash_reserve_usd=50_000.0,
        min_deploy_buffer_usd=25_000.0,
    ))

    # Calibrate cache via fast zero-network scan, then verify fast_tick invests immediately from live spot
    bull_df = _make_ohlcv(90, start=100.0, drift=0.008, vol=0.009, seed=101)
    bear_df = _make_ohlcv(90, start=100.0, drift=-0.005, vol=0.015, seed=202)
    opps = mgr.scan_opportunities(
        long_candidates=["MU", "ENPH"],
        short_candidates=[],
        open_equity_symbols=set(),
        ohlcv_daily_map={"MU": bull_df, "ENPH": bear_df},
    )
    assert opps[0]["ticker"] == "MU"
    assert opps[0]["mc_verdict"] in ("MC_STRONG_BUY", "MC_BUY")

    res_tick = mgr.run_fast_tick(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"MU": 145.0, "ENPH": 85.0},
    )
    assert res_tick["mode"] == "FAST_TICK"
    assert res_tick["mc_compute_ms"] < 35.0
    buys = [a for a in res_tick["actions_taken"] if a["action"] == "OPEN_LONG" and a["symbol"] == "MU"]
    assert len(buys) == 1
    assert buys[0]["ok"] is True

    positions = pe.load_portfolio()["positions"]
    assert len(positions) == 1
    assert positions[0]["stop_loss_price"] is not None
    assert positions[0]["take_profit_price"] is not None


def test_simulate_portfolio_monte_carlo_multi_asset():
    from tools.auto_portfolio_manager import simulate_portfolio_monte_carlo

    empty_res = simulate_portfolio_monte_carlo([], cash_balance=100_000.0, horizon_days=20, n_paths=1000)
    assert empty_res["available"] is False
    assert empty_res["current_equity"] == 100_000.0

    bull_df = _make_ohlcv(70, start=100.0, drift=0.005, vol=0.012, seed=12)
    bear_df = _make_ohlcv(70, start=100.0, drift=-0.003, vol=0.016, seed=34)
    soon_exp = (datetime.date.today() + datetime.timedelta(days=45)).isoformat()
    positions = [
        {"symbol": "NVDA", "asset_class": "Equities", "side": "BUY", "quantity": 100.0, "current_price": 150.0, "market_value": 15000.0, "multiplier": 1.0},
        {"symbol": "ENPH", "asset_class": "Equities", "side": "SELL", "quantity": 50.0, "current_price": 80.0, "market_value": 4000.0, "multiplier": 1.0},
        {
            "symbol": "NVDA",
            "asset_class": "Options",
            "side": "BUY",
            "quantity": 2.0,
            "current_price": 10.0,
            "market_value": 2000.0,
            "multiplier": 100.0,
            "option_meta": {"underlying": "NVDA", "strike": 145.0, "option_type": "call", "expiration": soon_exp, "volatility": 0.40},
        },
    ]

    mc = simulate_portfolio_monte_carlo(
        positions=positions,
        cash_balance=50_000.0,
        horizon_days=30,
        n_paths=2000,
        ohlcv_map={"NVDA": bull_df, "ENPH": bear_df},
    )
    assert mc["available"] is True
    assert mc["current_equity"] == 71_000.0
    assert mc["fan_p05"][0] == mc["fan_p50"][0] == mc["fan_p95"][0] == 71_000.0
    assert mc["fan_p05"][-1] <= mc["fan_p25"][-1] <= mc["fan_p50"][-1] <= mc["fan_p75"][-1] <= mc["fan_p95"][-1]
    assert mc["cvar_95_dollar"] <= mc["var_95_dollar"]
    assert len(mc["days"]) == 31
    assert mc["compute_ms"] < 1500.0


def test_alpaca_v2_url_normalization_and_bracket_payload(monkeypatch):
    import json
    from tools.broker_client import AlpacaBrokerClient

    ap = AlpacaBrokerClient(
        api_key="PK_TEST_123456",
        secret_key="SK_TEST_123456",
        is_paper=True,
        base_url="https://paper-api.alpaca.markets/v2",
    )
    assert ap.base_url == "https://paper-api.alpaca.markets"

    captured = {}

    class _Resp:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return json.dumps({"id": "ord_123", "status": "accepted"}).encode("utf-8")

    def _fake_urlopen(req, timeout=12):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    ok, msg, resp = ap.submit_order(
        symbol="NVDA",
        quantity=10,
        side="BUY",
        order_type="market",
        order_class="bracket",
        take_profit_price=195.0,
        stop_loss_price=132.0,
    )
    assert ok is True
    assert captured["url"] == "https://paper-api.alpaca.markets/v2/orders"
    assert captured["body"]["order_class"] == "bracket"
    assert captured["body"]["take_profit"]["limit_price"] == "195.0"
    assert captured["body"]["stop_loss"]["stop_price"] == "132.0"


def test_alpaca_market_stream_payload_parsing():
    from tools.alpaca_stream import AlpacaMarketStream

    ticks = []
    stream = AlpacaMarketStream(
        api_key="PK_TEST",
        secret_key="SK_TEST",
        on_tick=lambda sym, px: ticks.append((sym, px)),
    )
    stream.process_stream_payload('[{"T": "success", "msg": "authenticated"}]')
    assert stream._authenticated is True

    cnt = stream.process_stream_payload(
        '[{"T": "t", "S": "NVDA", "p": 152.35}, {"T": "q", "S": "MU", "bp": 640.0, "ap": 642.0}]'
    )
    assert cnt == 2
    fresh = stream.get_fresh_prices(["NVDA", "MU"], max_age_seconds=10.0)
    assert fresh["NVDA"] == 152.35
    assert fresh["MU"] == 641.0
    assert ("NVDA", 152.35) in ticks


def test_leverage_margin_buying_power_and_cap(tmp_path):
    pf = tmp_path / "lev_pf.json"
    pe = PaperTradingEngine(
        portfolio_file=str(pf),
        initial_capital=100_000.0,
        enforce_journal_gate=False,
        max_leverage=2.5,
    )
    st0 = pe.load_portfolio()
    assert st0["buying_power"] == pytest.approx(250_000.0, abs=0.01)

    # Deploy $150k (> $100k cash, within $250k 2.5x margin buying power)
    ok1, _, _ = pe.execute_trade("SPY", "Equities", "BUY", quantity=300.0, price=500.0)
    assert ok1 is True
    st1 = pe.load_portfolio()
    assert st1["cash_balance"] == pytest.approx(-50_000.0, abs=0.01)
    assert st1["margin_used"] == pytest.approx(50_000.0, abs=0.01)
    assert st1["total_equity"] == pytest.approx(100_000.0, abs=0.01)
    assert st1["leverage_ratio"] == pytest.approx(1.5, abs=0.02)
    assert st1["buying_power"] == pytest.approx(100_000.0, abs=0.01)

    # Trying to exceed 2.5x leverage ($120k > $100k remaining buying power) is rejected
    ok2, msg2, _ = pe.execute_trade("QQQ", "Equities", "BUY", quantity=240.0, price=500.0)
    assert ok2 is False
    assert "Insufficient Cash" in msg2


def test_day_trading_intraday_and_futures_risk_rules():
    cfg = AutoPilotConfig(
        enable_day_trading_mode=True,
        intraday_stop_loss_pct=4.0,
        intraday_take_profit_pct=10.0,
        intraday_trailing_activation_pct=4.0,
        intraday_trailing_drawdown_pct=1.5,
        futures_stop_loss_pct=25.0,
        futures_take_profit_pct=60.0,
        enable_trailing_stop=True,
    )
    hwm = {"POS_DT": 5.5, "POS_FUT": 28.0}
    sig = {"rsi14": 60.0, "trend": "UPTREND", "macd_hist": 0.2, "ema9": 102.0, "ema21": 100.0}

    # Day-trade position peaked at +5.5% and pulled back to +3.8% (drawdown 1.7% > 1.5%) -> TRAILING_LOCK
    ev_dt = evaluate_position_risk_and_chart(
        {
            "position_id": "POS_DT",
            "symbol": "TQQQ",
            "asset_class": "Equities",
            "strategy_type": "Day-Trade ORB Leveraged",
            "side": "BUY",
            "quantity": 100.0,
            "entry_price": 50.0,
            "current_price": 51.9,
            "unrealized_pnl": 190.0,
            "unrealized_pnl_pct": 3.8,
        },
        sig,
        cfg,
        hwm,
    )
    assert ev_dt["should_close"] is True
    assert ev_dt["trigger_type"] == "TRAILING_LOCK"

    # Futures position down -15% on margin stays open (futures_stop_loss_pct=25%), whereas -26% stops out
    ev_fut_hold = evaluate_position_risk_and_chart(
        {
            "position_id": "POS_FUT_H",
            "symbol": "GC=F",
            "asset_class": "Futures",
            "side": "BUY",
            "quantity": 1.0,
            "entry_price": 3600.0,
            "current_price": 3585.0,
            "unrealized_pnl": -1500.0,
            "unrealized_pnl_pct": -15.0,
        },
        sig,
        cfg,
        hwm,
    )
    assert ev_fut_hold["should_close"] is False

    ev_fut_stop = evaluate_position_risk_and_chart(
        {
            "position_id": "POS_FUT_S",
            "symbol": "GC=F",
            "asset_class": "Futures",
            "side": "BUY",
            "quantity": 1.0,
            "entry_price": 3600.0,
            "current_price": 3573.0,
            "unrealized_pnl": -2700.0,
            "unrealized_pnl_pct": -27.0,
        },
        sig,
        cfg,
        hwm,
    )
    assert ev_fut_stop["should_close"] is True
    assert ev_fut_stop["trigger_type"] == "STOP_LOSS"


def test_day_trading_leveraged_batch_deploy_and_margin_skill(tmp_path):
    from tools.day_trader_skill import DayTraderSkillBridge

    pf = tmp_path / "dt_pf.json"
    cfg_path = tmp_path / "dt_cfg.json"
    state_path = tmp_path / "dt_state.json"
    log_path = tmp_path / "dt_log.jsonl"

    pe = PaperTradingEngine(portfolio_file=str(pf), initial_capital=500_000.0, enforce_journal_gate=False)
    # Pre-deploy $460k so only $40k cash remains, requiring 2.5x margin to open new leveraged trades
    ok0, _, _ = pe.execute_trade("SPY", "Equities", "BUY", quantity=920.0, price=500.0)
    assert ok0 is True

    mgr = AutoPortfolioManager(engine=pe, config_path=str(cfg_path), state_path=str(state_path), log_path=str(log_path))
    mgr.update_config(AutoPilotConfig(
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
    ))

    bull_tqqq = _make_ohlcv(90, start=40.0, drift=0.008, vol=0.007, seed=31)
    bull_soxl = _make_ohlcv(90, start=35.0, drift=0.006, vol=0.008, seed=11)
    px_tqqq = float(bull_tqqq["Close"].iloc[-1])
    px_soxl = float(bull_soxl["Close"].iloc[-1])

    res = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"SPY": 500.0, "TQQQ": px_tqqq, "SOXL": px_soxl},
        intraday_ohlcv_override={"SPY": bull_tqqq, "TQQQ": bull_tqqq, "SOXL": bull_soxl},
        daily_ohlcv_override={"TQQQ": bull_tqqq, "SOXL": bull_soxl},
    )
    opens = [a for a in res["actions_taken"] if a.get("action") == "OPEN_LONG" and a.get("ok")]
    assert len(opens) == 2
    assert res["leverage_ratio"] > 1.0

    # Also verify DayTraderSkillBridge allows margin & OCC options when flags set
    dts = DayTraderSkillBridge()
    opt_res = dts.plan_and_size_trade(
        symbol="NVDA261218C00152000",
        entry_price=8.0,
        stop_loss_price=5.2,
        take_profit_price=13.2,
        equity_usd=500_000.0,
        cash_usd=40_000.0,
        allow_margin=True,
        allow_options=True,
        buying_power_usd=500_000.0,
    )
    assert opt_res["passed"] is True


def test_dynamic_watchlist_discovery_and_revision(tmp_path, monkeypatch):
    import tools.auto_portfolio_manager as apm

    pf = tmp_path / "pf.json"
    pe = PaperTradingEngine(portfolio_file=str(pf), initial_capital=500_000.0, enforce_journal_gate=False)
    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "cfg.json"),
        state_path=str(tmp_path / "state.json"),
        log_path=str(tmp_path / "log.jsonl"),
    )
    cfg = AutoPilotConfig(
        enable_dynamic_watchlist=True,
        watchlist_max_long_candidates=50,
        watchlist_max_short_candidates=20,
        watchlist_refresh_minutes=30,
    )
    mgr.update_config(cfg)

    monkeypatch.setattr(
        apm,
        "discover_live_market_movers",
        lambda max_per_bucket=8: {"longs": ["SMCI", "ARM"], "shorts": ["LCID"]},
    )

    longs, shorts, meta = mgr.get_active_candidate_universe(cfg)
    assert meta["enabled"] is True
    assert "SMCI" in longs
    assert "SPY" in longs
    assert "LCID" in shorts
    assert len(longs) >= 20

    # Simulate 4 consecutive misses for an unprotected weak ticker -> pruned
    weak_op = {
        "ticker": "WEAKTEST",
        "bias": "LONG",
        "momentum_score": 15,
        "avg_volume": 100_000.0,
        "mc_expected_pnl_usd": -500.0,
        "trend": "DOWNTREND",
    }
    strong_op = {
        "ticker": "SMCI",
        "bias": "LONG",
        "momentum_score": 88,
        "avg_volume": 5_000_000.0,
        "mc_expected_pnl_usd": 1200.0,
        "trend": "UPTREND",
    }
    spy_weak = {
        "ticker": "SPY",
        "bias": "LONG",
        "momentum_score": 20,
        "avg_volume": 100_000.0,
        "mc_expected_pnl_usd": -200.0,
        "trend": "DOWNTREND",
    }

    rev = {}
    for _ in range(4):
        rev = mgr.revise_dynamic_watchlist([weak_op, strong_op, spy_weak], portfolio_state={"positions": []}, cfg=cfg)

    assert rev["revised"] is True
    assert "WEAKTEST" in rev["pruned"]
    assert "SPY" not in rev["pruned"]  # Core benchmark always protected

    dw = apm.load_dynamic_watchlist(mgr.dynamic_watchlist_path)
    assert "SMCI" in dw["longs"]
    assert "WEAKTEST" not in dw["longs"]


def test_per_ticker_risk_adjusted_limits():
    from tools.auto_portfolio_manager import compute_ticker_risk_adjusted_limit

    cfg = AutoPilotConfig(
        max_deploy_equity_pct=0.15,
        derivatives_budget_pct=0.08,
        enable_vol_adjusted_limits=True,
        target_annual_vol_pct=25.0,
    )

    low_vol_mega = {
        "ticker": "MSFT",
        "spot_price": 420.0,
        "gs_vol_pct": 18.0,
        "mc_cvar_95_pct": 9.0,
        "mc_sharpe_est": 0.90,
        "mc_prob_profit_pct": 64.0,
        "avg_volume": 20_000_000.0,
        "gs_beta": 1.0,
    }
    high_vol_risky = {
        "ticker": "MSTR",
        "spot_price": 300.0,
        "gs_vol_pct": 75.0,
        "mc_cvar_95_pct": 30.0,
        "mc_sharpe_est": 0.10,
        "mc_prob_profit_pct": 51.0,
        "avg_volume": 100_000.0,
        "gs_beta": 2.2,
    }

    lim_low = compute_ticker_risk_adjusted_limit(low_vol_mega, cfg)
    lim_high = compute_ticker_risk_adjusted_limit(high_vol_risky, cfg)

    assert lim_low["equity_limit_pct"] > lim_high["equity_limit_pct"]
    assert lim_low["derivatives_limit_pct"] > lim_high["derivatives_limit_pct"]
    assert lim_high["equity_limit_pct"] >= 0.03
    assert lim_low["equity_limit_pct"] <= 0.22


def test_atomic_state_save_retries_windows_permission_error_and_cleans_tmp(tmp_path, monkeypatch):
    import os
    from concurrent.futures import ThreadPoolExecutor
    import tools.auto_portfolio_manager as apm

    state_path = tmp_path / "auto_pilot_state.json"
    apm.save_auto_pilot_state({"high_water_marks": {"uuid-1": 12.5}}, str(state_path))

    # 1. Transient PermissionError on os.replace (e.g., Windows WinError 5 reader/AV lock) recovers cleanly
    real_replace = os.replace
    attempts = {"n": 0}

    def _flaky_replace(src, dst):
        attempts["n"] += 1
        if attempts["n"] <= 3:
            raise PermissionError(5, "Access is denied", src, None, dst)
        return real_replace(src, dst)

    monkeypatch.setattr(apm.os, "replace", _flaky_replace)
    monkeypatch.setattr(apm.time, "sleep", lambda _s: None)

    apm.save_auto_pilot_state({"high_water_marks": {"uuid-1": 15.0}}, str(state_path))
    assert attempts["n"] == 4
    assert apm.load_auto_pilot_state(str(state_path))["high_water_marks"] == {"uuid-1": 15.0}
    assert list(tmp_path.glob("*.tmp.*")) == []

    # 2. Persistent PermissionError raises after retries AND cleans up temporary file
    def _always_fail_replace(src, dst):
        raise PermissionError(5, "Access is denied", src, None, dst)

    monkeypatch.setattr(apm.os, "replace", _always_fail_replace)
    with pytest.raises(PermissionError):
        apm.save_auto_pilot_state({"high_water_marks": {"uuid-1": 18.0}}, str(state_path))
    assert list(tmp_path.glob("*.tmp.*")) == []
    monkeypatch.setattr(apm.os, "replace", real_replace)

    # 3. Transient PermissionError during load_auto_pilot_state retries instead of wiping state
    real_open = open
    read_attempts = {"n": 0}

    def _flaky_open(file, mode="r", *args, **kwargs):
        if os.path.abspath(str(file)) == os.path.abspath(str(state_path)) and "r" in mode:
            read_attempts["n"] += 1
            if read_attempts["n"] <= 2:
                raise PermissionError(5, "Access is denied", str(file))
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", _flaky_open)
    loaded = apm.load_auto_pilot_state(str(state_path))
    assert read_attempts["n"] == 3
    assert loaded["high_water_marks"] == {"uuid-1": 15.0}
    monkeypatch.undo()

    # 4. Concurrent writers + readers stay consistent with zero temp leftovers
    def _worker(idx: int):
        apm.save_auto_pilot_state({"high_water_marks": {"uuid-1": float(idx)}, "tick": idx}, str(state_path))
        return apm.load_auto_pilot_state(str(state_path))["high_water_marks"].get("uuid-1")

    with ThreadPoolExecutor(max_workers=6) as pool:
        vals = list(pool.map(_worker, range(24)))

    assert len(vals) == 24
    assert all(v is not None for v in vals)
    assert list(tmp_path.glob("*.tmp.*")) == []


def test_fast_tick_skips_unchanged_state_writes_and_ui_readonly_preserves_state(tmp_path, monkeypatch):
    import os
    from zoneinfo import ZoneInfo
    import tools.auto_portfolio_manager as apm
    from tools.desk_data_loader import _safe_read_json

    pf_path = tmp_path / "pf.json"
    cfg_path = tmp_path / "cfg.json"
    state_path = tmp_path / "auto_pilot_state.json"
    log_path = tmp_path / "log.jsonl"

    pe = PaperTradingEngine(portfolio_file=str(pf_path), initial_capital=100_000.0, enforce_journal_gate=False)
    ok, _, pos = pe.execute_trade("NVDA", "Equities", "BUY", quantity=10.0, price=100.0, queue_if_closed=False)
    assert ok is True

    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(cfg_path),
        state_path=str(state_path),
        log_path=str(log_path),
    )
    mgr.update_config(AutoPilotConfig(enabled=True, allow_after_hours_paper=True, auto_deploy_cash=False))

    save_calls = []
    real_save = apm.save_auto_pilot_state

    def _counting_save(state, path=apm.DEFAULT_STATE_PATH):
        save_calls.append(path)
        return real_save(state, path)

    monkeypatch.setattr(apm, "save_auto_pilot_state", _counting_save)
    now_et = datetime.datetime(2026, 12, 16, 10, 0, tzinfo=ZoneInfo("America/New_York"))

    # First fast tick materializes normalized state; second identical idle tick must NOT rewrite disk
    mgr.run_fast_tick(execute_trades=True, force_after_hours=True, quotes_override={"NVDA": 100.0}, now_et_override=now_et)
    assert len(save_calls) == 1
    mgr.run_fast_tick(execute_trades=True, force_after_hours=True, quotes_override={"NVDA": 100.0}, now_et_override=now_et)
    assert len(save_calls) == 1

    # Rising price updates HWM -> persists immediately
    mgr.run_fast_tick(execute_trades=True, force_after_hours=True, quotes_override={"NVDA": 105.0}, now_et_override=now_et)
    assert len(save_calls) == 2

    # UI read-only mode (persist_state=False) must NOT write state_path
    bull_df = _make_ohlcv(70, start=100.0, drift=0.008, vol=0.009, seed=101)
    mgr.analyze_invested_charts(
        portfolio_state=pe.load_portfolio(),
        ohlcv_map={"NVDA": bull_df},
        persist_state=False,
    )
    mgr.scan_opportunities(
        long_candidates=["NVDA"],
        short_candidates=[],
        ohlcv_daily_map={"NVDA": bull_df},
        persist_state=False,
    )
    assert len(save_calls) == 2

    # When persist_state=True after OHLCV fetch, concurrent daemon updates must not be clobbered
    def _concurrent_fetch(*_args, **_kwargs):
        cur = apm.load_auto_pilot_state(str(state_path))
        cur["symbol_exit_timestamps"] = {"MSFT": "2026-12-16T10:01:00-05:00"}
        real_save(cur, str(state_path))
        return {"NVDA": bull_df}

    monkeypatch.setattr(apm, "batch_fetch_ohlcv", _concurrent_fetch)
    mgr.analyze_invested_charts(portfolio_state=pe.load_portfolio(), persist_state=True)
    final_state = apm.load_auto_pilot_state(str(state_path))
    assert final_state["symbol_exit_timestamps"] == {"MSFT": "2026-12-16T10:01:00-05:00"}
    assert final_state["high_water_marks"][pos["trade_uuid"]] >= 4.9

    # desk_data_loader._safe_read_json also recovers from transient Windows PermissionError
    real_open = open
    attempts = {"n": 0}

    def _flaky_read_open(file, mode="r", *args, **kwargs):
        if os.path.abspath(str(file)) == os.path.abspath(str(state_path)) and "r" in mode:
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise PermissionError(5, "Access is denied", str(file))
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", _flaky_read_open)
    monkeypatch.setattr("tools.desk_data_loader.time.sleep", lambda _s: None)
    loaded = _safe_read_json(state_path)
    assert attempts["n"] == 3
    assert isinstance(loaded, dict)
    assert loaded["symbol_exit_timestamps"] == {"MSFT": "2026-12-16T10:01:00-05:00"}

    # Tail-read helpers handle large logs cleanly without reading full file unnecessarily
    import json as _json
    large_log = tmp_path / "large_auto_pilot.jsonl"
    padding_line = _json.dumps({"tick": -1, "pad": "x" * 2048}) + "\n"
    with open(large_log, "w", encoding="utf-8") as fh:
        for _ in range(300):  # ~620KB > 512KB tail window
            fh.write(padding_line)
        for idx in range(5):
            fh.write(_json.dumps({"tick": idx}) + "\n")
    recent = apm.read_recent_auto_logs(limit=3, log_path=str(large_log))
    assert [r["tick"] for r in recent] == [4, 3, 2]


def test_open_market_now_et_override_passes_session_clock_to_day_trader_skill(tmp_path):
    from zoneinfo import ZoneInfo
    from tools.desk_config import DeskV2Config

    pf_path = tmp_path / "pf.json"
    pe = PaperTradingEngine(portfolio_file=str(pf_path), initial_capital=500_000.0, enforce_journal_gate=False)
    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "cfg.json"),
        state_path=str(tmp_path / "state.json"),
        log_path=str(tmp_path / "log.jsonl"),
        desk_v2_config=DeskV2Config(enable_macro_regime_gate=False),
        blocked_trades_log_path=str(tmp_path / "blocked.jsonl"),
        shadow_trades_log_path=str(tmp_path / "shadow.jsonl"),
    )
    mgr.update_config(AutoPilotConfig(
        enabled=True,
        allow_after_hours_paper=False,
        auto_deploy_cash=True,
        enforce_day_trader_skill=True,
        enable_ai_committee_gate=False,
        enable_news_due_diligence=False,
        enable_news_discovery=False,
        enable_dynamic_watchlist=False,
        cash_reserve_usd=50_000.0,
        min_deploy_buffer_usd=10_000.0,
    ))

    bull_df = _make_ohlcv(90, start=100.0, drift=0.004, vol=0.007, seed=101)
    open_et = datetime.datetime(2026, 12, 17, 10, 15, tzinfo=ZoneInfo("America/New_York"))
    res = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=False,
        quotes_override={"NVDA": float(bull_df["Close"].iloc[-1])},
        intraday_ohlcv_override={"NVDA": bull_df},
        daily_ohlcv_override={"NVDA": bull_df},
        now_et_override=open_et,
    )
    assert res["market_open"] is True
    assert res["execution_enabled"] is True
    opens = [a for a in res["actions_taken"] if a.get("ok") and str(a.get("action", "")).startswith("OPEN_")]
    assert len(opens) >= 1, res["actions_taken"]


def test_fast_tick_not_blocked_by_slow_network_mtm_and_preserves_state(tmp_path, monkeypatch):
    """Task 1.1: Slow mark_to_market network I/O + scan must not stall concurrent fast stop-loss exits or clobber state."""
    import threading
    import time
    from zoneinfo import ZoneInfo
    from tools.desk_config import DeskV2Config

    pf_path = tmp_path / "pf.json"
    pe = PaperTradingEngine(
        portfolio_file=str(pf_path),
        initial_capital=500_000.0,
        enforce_journal_gate=False,
        real_brokerage_mode=True,
    )
    open_et = datetime.datetime(2026, 12, 17, 10, 15, tzinfo=ZoneInfo("America/New_York"))
    ok, _, pos = pe.execute_trade(
        "NVDA", "Equities", "BUY", 100.0, 150.0,
        current_time=open_et, stop_loss_price=110.0,
    )
    assert ok is True

    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "cfg.json"),
        state_path=str(tmp_path / "state.json"),
        log_path=str(tmp_path / "log.jsonl"),
        desk_v2_config=DeskV2Config(enable_macro_regime_gate=False),
        blocked_trades_log_path=str(tmp_path / "blocked.jsonl"),
        shadow_trades_log_path=str(tmp_path / "shadow.jsonl"),
    )
    mgr.update_config(AutoPilotConfig(
        enabled=True,
        allow_after_hours_paper=True,
        auto_deploy_cash=False,
        enable_ai_committee_gate=False,
        enable_news_due_diligence=False,
        enable_news_discovery=False,
        enable_dynamic_watchlist=False,
        equity_stop_loss_pct=8.0,
    ))

    # Pre-seed a fast-tick close & HWM for a 2nd position before slow scan merges state
    slow_started = threading.Event()
    slow_release = threading.Event()

    def _slow_fetch(positions, open_orders=None):
        slow_started.set()
        slow_release.wait(timeout=3.0)
        return {"NVDA": 150.0}

    monkeypatch.setattr(pe, "_batch_fetch_live_quotes", _slow_fetch)
    monkeypatch.setattr(AutoPortfolioManager, "analyze_invested_charts", lambda self, **_kw: {"evaluations": [], "chart_frames": {}, "chart_signals": {}, "high_water_marks": {}})
    monkeypatch.setattr(AutoPortfolioManager, "scan_opportunities", lambda self, **_kw: [])
    monkeypatch.setattr(mgr.ai_committee, "evaluate_quant_agents", lambda *_a, **_kw: {})
    monkeypatch.setattr(mgr.ai_committee, "trigger_async_review_if_stale", lambda *_a, **_kw: {"candidate_verdicts": {}})

    slow_done = threading.Event()
    def _run_slow():
        try:
            mgr.run_slow_scan(execute_trades=True, force_after_hours=True, now_et_override=open_et)
        finally:
            slow_done.set()

    t = threading.Thread(target=_run_slow, daemon=True)
    t.start()
    assert slow_started.wait(timeout=2.0)

    t0 = time.perf_counter()
    fast_res = mgr.run_fast_tick(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"NVDA": 130.0},
        now_et_override=open_et + datetime.timedelta(seconds=5),
    )
    fast_elapsed = time.perf_counter() - t0
    slow_release.set()
    assert slow_done.wait(timeout=10.0)

    # Fast tick must execute protective exit promptly (< 0.8s) without waiting on the 3s slow network call
    assert fast_elapsed < 0.8, f"Fast tick blocked on slow scan/network lock ({fast_elapsed:.2f}s)"
    closes = [a for a in fast_res["actions_taken"] if a.get("action") == "CLOSE" and a.get("ok")]
    assert len(closes) == 1 and closes[0]["symbol"] == "NVDA"
    # Slow scan finishing later must NOT erase symbol_exit_timestamps recorded by fast_tick
    from tools.auto_portfolio_manager import load_auto_pilot_state
    final_state = load_auto_pilot_state(str(tmp_path / "state.json"))
    assert "NVDA" in (final_state.get("symbol_exit_timestamps") or {})


def test_signal_cache_populated_for_candidates_and_not_poisoned_by_empty_df(tmp_path):
    """Task 1.1: scan_opportunities populates _LAST_SIGNAL_CACHE; empty OHLCV never overwrites valid cache."""
    import tools.auto_portfolio_manager as apm_mod

    pf = tmp_path / "pf.json"
    pe = PaperTradingEngine(portfolio_file=str(pf), initial_capital=200_000.0, enforce_journal_gate=False)
    pe.execute_trade("NVDA", "Equities", "BUY", 10.0, 150.0, queue_if_closed=False)
    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "cfg.json"),
        state_path=str(tmp_path / "state.json"),
        log_path=str(tmp_path / "log.jsonl"),
    )
    bull_df = _make_ohlcv(90, start=100.0, drift=0.004, vol=0.008, seed=17)
    mgr.scan_opportunities(
        open_equity_symbols={"NVDA"},
        ohlcv_daily_map={"NVDA": bull_df, "MSFT": bull_df},
        cfg=AutoPilotConfig(enabled=False, enable_news_due_diligence=False, enable_dynamic_watchlist=False),
    )
    with apm_mod._CACHE_LOCK:
        msft_sig = dict(apm_mod._LAST_SIGNAL_CACHE.get("MSFT") or {})
        nvda_sig = dict(apm_mod._LAST_SIGNAL_CACHE.get("NVDA") or {})
    assert msft_sig.get("available") is True
    assert nvda_sig.get("available") is True

    # Empty analyze_invested_charts fetch must NOT overwrite valid cached NVDA signal with available=False
    mgr.analyze_invested_charts(
        portfolio_state=pe.load_portfolio(),
        ohlcv_map={"NVDA": pd.DataFrame()},
        persist_state=False,
    )
    with apm_mod._CACHE_LOCK:
        nvda_after = dict(apm_mod._LAST_SIGNAL_CACHE.get("NVDA") or {})
    assert nvda_after.get("available") is True


def test_fast_risk_daemon_uses_real_brokerage_mode_and_exits_nonzero_on_fatal_error(monkeypatch):
    """Task 1.1: daemon main() enables real_brokerage_mode=True and exits non-zero when MAX_CONSECUTIVE_ERRORS trips."""
    import scripts.fast_risk_daemon as daemon_mod

    captured_pe_kw = {}
    class _FakePE:
        def __init__(self, **kw):
            captured_pe_kw.update(kw)
        def load_portfolio(self):
            return {"positions": []}

    monkeypatch.setenv("TELEGRAM_BOT_POLLING_ENABLED", "false")
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    monkeypatch.setattr("sys.argv", ["fast_risk_daemon.py"])
    monkeypatch.setattr(daemon_mod, "PaperTradingEngine", _FakePE)
    monkeypatch.setattr(daemon_mod, "AutoPortfolioManager", lambda **_kw: type("M", (), {"get_config": lambda s: AutoPilotConfig(enabled=False)})())
    monkeypatch.setattr(daemon_mod, "get_alpaca_stream", lambda: type("S", (), {"is_configured": False, "stop": lambda s: None})())
    monkeypatch.setattr(daemon_mod, "save_fast_daemon_status", lambda *_a, **_kw: None)
    monkeypatch.setattr(daemon_mod, "is_kill_switch_active", lambda: (False, ""))
    monkeypatch.setattr(daemon_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr("tools.alert_dispatcher.dispatch_system_issue_alert", lambda *_a, **_kw: None)
    monkeypatch.setattr("tools.antigravity_autofix.dispatch_issue_to_antigravity", lambda *_a, **_kw: None)
    monkeypatch.setattr(daemon_mod, "run_daemon_iteration", lambda **_kw: (_ for _ in ()).throw(RuntimeError("boom")))

    with pytest.raises(SystemExit) as exc_info:
        daemon_mod.main()
    assert exc_info.value.code == 1
    assert captured_pe_kw.get("real_brokerage_mode") is True


def test_save_fast_daemon_status_handles_windows_permission_error_and_heartbeat_failure(tmp_path, monkeypatch):
    import tools.auto_portfolio_manager as apm
    from scripts import fast_risk_daemon

    status_path = tmp_path / "fast_daemon_status.json"
    apm.save_fast_daemon_status({"running": True, "ticks": 1}, str(status_path))
    assert apm.load_fast_daemon_status(str(status_path))["ticks"] == 1

    with monkeypatch.context() as mp:
        mp.setattr(apm.time, "sleep", lambda _s: None)
        with open(status_path, "r", encoding="utf-8"):
            apm.save_fast_daemon_status({"running": True, "ticks": 2}, str(status_path))
        assert apm.load_fast_daemon_status(str(status_path))["ticks"] == 2
        assert list(tmp_path.glob("*.tmp.*")) == []

        def _always_fail_replace(src, dst):
            raise PermissionError(5, "Access is denied", src, None, dst)

        mp.setattr(apm.os, "replace", _always_fail_replace)
        apm.save_fast_daemon_status({"running": True, "ticks": 3}, str(status_path))
        assert apm.load_fast_daemon_status(str(status_path))["ticks"] == 3
        assert list(tmp_path.glob("*.tmp.*")) == []

    pf = tmp_path / "portfolio.json"
    pe = PaperTradingEngine(portfolio_file=str(pf), initial_capital=100_000.0, enforce_journal_gate=False)
    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "cfg.json"),
        state_path=str(tmp_path / "state.json"),
        log_path=str(tmp_path / "log.jsonl"),
    )
    mgr.update_config(AutoPilotConfig(enabled=False, slow_scan_seconds=60))
    monkeypatch.setattr(
        mgr,
        "run_fast_tick",
        lambda **kw: {
            "timestamp_et": "2026-12-17T06:20:00-05:00",
            "market_open": False,
            "execution_enabled": False,
            "latency_ms": 10.0,
            "total_equity": 100000.0,
            "cash_balance": 100000.0,
            "unrealized_pnl": 0.0,
            "realized_pnl": 0.0,
            "open_positions": 0,
            "actions_taken": [],
        },
    )
    monkeypatch.setattr(
        fast_risk_daemon,
        "save_fast_daemon_status",
        lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError(5, "Access is denied")),
    )
    step = fast_risk_daemon.run_daemon_iteration(
        mgr,
        last_slow_ts=1e12,
        ticks_count=3,
        started_at="2026-12-17T04:23:25+00:00",
        status_path=str(status_path),
        force_slow=False,
    )
    assert step["ticks"] == 4
    assert step["status"]["ticks"] == 4








