"""
tests/test_risk_budget.py
Offline unit tests for Milestone 3 (Desk V2 Portfolio Risk Budgeting & Live-Session Guardrails):
1. High-vol vs. low-vol ATR sizing equal NAV risk + 8% single-name cap + ATR intraday exit bands
2. GICS sector cap blocking correlated tech exposure past 25% gross (plus "OTHER" fallback)
3. SPY/QQQ dollar-beta collar blocking further shorts past -35% net beta exposure
4. Sub-$10 and illiquid short rejection
5. Intraday -2.0% drawdown kill-switch & 3-round-trip cap halting entries while keeping exits active + Telegram alert
6. 20-minute post-exit cooldown & 15:26 ET EOD cutoff blocking new entries while exits execute (incl. daemon & chart cycle)
7. BRK-B -> BRK.B Alpaca mirroring & mandatory standalone protective stop fallback on bracket failure
8. Blocked-trade JSONL audit log readability via load_blocked_trades_log + HWM migration & TRAILING_LOCK > 1% guard
"""

from __future__ import annotations

import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from scripts.fast_risk_daemon import run_daemon_iteration
from tools.auto_portfolio_manager import (
    AutoPilotConfig,
    AutoPortfolioManager,
    evaluate_position_risk_and_chart,
    get_position_hwm_key,
    migrate_auto_pilot_state,
)
from tools.chart_strategy_engine import run_chart_strategy_cycle
from tools.desk_config import DeskV2Config
from tools.desk_data_loader import load_blocked_trades_log
from tools.paper_trading import PaperTradingEngine
from tools.risk_budget import (
    RiskBudgetEngine,
    compute_atr_exit_bands,
    compute_vol_targeted_position_size,
    evaluate_daily_circuit_breakers,
    get_gics_sector,
)

ET_TZ = ZoneInfo("America/New_York")


def _make_trend_ohlcv(n: int = 80, start: float = 100.0, drift: float = 0.008, vol: float = 0.007, seed: int = 15) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.date_range(end=pd.Timestamp.today(), periods=n, freq="B")
    closes = [start]
    for _ in range(n - 1):
        closes.append(max(1.0, closes[-1] * (1.0 + drift + rng.normal(0.0, vol))))
    c_arr = np.array(closes)
    return pd.DataFrame(
        {
            "Open": c_arr * 0.998,
            "High": c_arr * 1.01,
            "Low": c_arr * 0.99,
            "Close": c_arr,
            "Volume": np.full(n, 2_500_000.0),
        },
        index=dates,
    )


def test_vol_targeted_sizing_equal_nav_risk_cap_and_atr_bands():
    cfg = DeskV2Config(
        risk_per_trade_nav_pct=0.0035,
        max_single_position_pct=0.08,
        atr_stop_multiplier=1.5,
        min_stop_distance_pct=0.005,
    )
    equity = 1_000_000.0  # Risk budget = $3,500, single-name cap = $80,000

    # High-vol stock vs. low-vol stock at same $100 entry price
    low_vol = compute_vol_targeted_position_size(
        equity_usd=equity,
        entry_price=100.0,
        atr14=4.0,  # 1.5 * 4 = $6 stop -> 3500 / 6 = 583 shares ($58.3k < $80k cap)
        config=cfg,
    )
    high_vol = compute_vol_targeted_position_size(
        equity_usd=equity,
        entry_price=100.0,
        atr14=12.0,  # 1.5 * 12 = $18 stop -> 3500 / 18 = 194 shares ($19.4k)
        config=cfg,
    )
    assert low_vol["shares"] > high_vol["shares"]
    assert abs(low_vol["actual_risk_usd"] - 3500.0) <= 100.0
    assert abs(high_vol["actual_risk_usd"] - 3500.0) <= 100.0

    # Ultra-low-vol stock hits the 8% max_single_position_pct ceiling ($80,000 -> 800 shares)
    ultra_low = compute_vol_targeted_position_size(
        equity_usd=equity,
        entry_price=100.0,
        atr14=0.5,  # Stop distance $0.75 -> unconstrained 4,666 shares -> capped at 800 shares
        config=cfg,
    )
    assert ultra_low["shares"] == 800
    assert ultra_low["notional_usd"] == pytest.approx(80_000.0)
    assert ultra_low["capped_by"] == "MAX_SINGLE_POSITION_PCT"

    # Explicit ATR intraday exit bands: 1.25x SL, 1.5x trail act, 0.6x trail dist, 3.0x TP
    bands = compute_atr_exit_bands(entry_price=100.0, atr14=2.0, side="BUY")
    assert bands["stop_loss_pct"] == pytest.approx(2.5)
    assert bands["trailing_activation_pct"] == pytest.approx(3.0)
    assert bands["trailing_drawdown_pct"] == pytest.approx(1.2)
    assert bands["take_profit_pct"] == pytest.approx(6.0)
    assert bands["stop_loss_price"] == pytest.approx(97.5)
    assert bands["take_profit_price"] == pytest.approx(106.0)


def test_gics_sector_cap_blocks_fifth_correlated_tech_trade(tmp_path):
    assert get_gics_sector("NVDA") == "Information Technology"
    assert get_gics_sector("JPM") == "Financials"
    assert get_gics_sector("UNKNOWN_XYZ") == "OTHER"

    cfg = DeskV2Config(
        risk_per_trade_nav_pct=0.0035,
        max_single_position_pct=0.08,
        max_sector_gross_pct=0.25,
        max_net_beta_exposure=2.0,  # Isolate sector cap in this test
    )
    engine = RiskBudgetEngine(config=cfg, blocked_trades_log_path=tmp_path / "blocked.jsonl")
    equity = 100_000.0

    # 3 existing Tech positions at $8,000 each = 24% gross (within 25% cap), low remaining room < min_order
    positions = [
        {"symbol": "NVDA", "side": "BUY", "quantity": 80, "current_price": 100.0},
        {"symbol": "AMD", "side": "BUY", "quantity": 80, "current_price": 100.0},
        {"symbol": "AVGO", "side": "BUY", "quantity": 80, "current_price": 100.0},
    ]

    # Try adding 4th/5th correlated tech stock ($8,000 would push sector to 32% > 25%) without scale-down
    res_block = engine.evaluate_entry(
        symbol="MU",
        side="BUY",
        entry_price=100.0,
        atr14=2.0,
        positions=positions,
        equity_usd=equity,
        allow_sector_scale_down=False,
        now_et=datetime.datetime(2026, 12, 15, 11, 0, tzinfo=ET_TZ),
    )
    assert res_block["allowed"] is False
    assert res_block["rule"] == "SECTOR_CONCENTRATION_CAP"

    # Adding a 4th already at 25.0% exact ($25k across 4 tech stocks) blocks even with scale-down enabled
    positions_at_cap = positions + [{"symbol": "MSFT", "side": "BUY", "quantity": 10, "current_price": 100.0}]
    res_5th = engine.evaluate_entry(
        symbol="CRWD",
        side="BUY",
        entry_price=100.0,
        atr14=2.0,
        positions=positions_at_cap,
        equity_usd=equity,
        allow_sector_scale_down=True,
        now_et=datetime.datetime(2026, 12, 15, 11, 0, tzinfo=ET_TZ),
    )
    assert res_5th["allowed"] is False
    assert res_5th["rule"] == "SECTOR_CONCENTRATION_CAP"


def test_spy_qqq_dollar_beta_collar_blocks_shorts_beyond_limit(tmp_path):
    cfg = DeskV2Config(
        risk_per_trade_nav_pct=0.0035,
        max_single_position_pct=0.08,
        max_sector_gross_pct=0.90,  # Isolate beta collar
        max_net_beta_exposure=0.35,
    )
    engine = RiskBudgetEngine(config=cfg, blocked_trades_log_path=tmp_path / "blocked.jsonl")
    equity = 100_000.0

    # Existing net-short portfolio: -$25,000 QQQ (beta 1.18) - $12,000 IWM (beta 1.15) = -0.433 net beta (< -0.35)
    positions = [
        {"symbol": "QQQ", "side": "SELL", "quantity": 50, "current_price": 500.0},
        {"symbol": "IWM", "side": "SELL", "quantity": 60, "current_price": 200.0},
    ]

    midday_et = datetime.datetime(2026, 12, 15, 11, 0, tzinfo=ET_TZ)

    # Further same-direction short is blocked
    res_short = engine.evaluate_entry(
        symbol="ORCL",
        side="SELL",
        entry_price=100.0,
        atr14=2.0,
        avg_volume=2_000_000.0,
        positions=positions,
        equity_usd=equity,
        now_et=midday_et,
    )
    assert res_short["allowed"] is False
    assert res_short["rule"] == "BETA_COLLAR_BREACH"

    # Validated regime override permits exception
    res_override = engine.evaluate_entry(
        symbol="ORCL",
        side="SELL",
        entry_price=100.0,
        atr14=2.0,
        avg_volume=2_000_000.0,
        positions=positions,
        equity_usd=equity,
        regime_override={"approved": True, "reason": "Macro breakdown confirmed"},
        now_et=midday_et,
    )
    assert res_override["allowed"] is True

    # Beta-neutralizing long hedge is permitted even when portfolio is net short -0.433
    res_hedge = engine.evaluate_entry(
        symbol="JPM",
        side="BUY",
        entry_price=100.0,
        atr14=2.0,
        positions=positions,
        equity_usd=equity,
        now_et=midday_et,
    )
    assert res_hedge["allowed"] is True


def test_sub_ten_dollar_and_illiquid_short_rejection(tmp_path):
    cfg = DeskV2Config(min_short_price_usd=10.0, min_short_avg_volume=500_000.0)
    engine = RiskBudgetEngine(config=cfg, blocked_trades_log_path=tmp_path / "blocked.jsonl")

    midday_et = datetime.datetime(2026, 12, 15, 11, 0, tzinfo=ET_TZ)
    res_sub10 = engine.evaluate_entry(
        symbol="PLUG",
        side="SELL",
        entry_price=4.25,
        avg_volume=10_000_000.0,
        equity_usd=100_000.0,
        now_et=midday_et,
    )
    assert res_sub10["allowed"] is False
    assert res_sub10["rule"] == "MIN_SHORT_PRICE_FILTER"

    res_illiquid = engine.evaluate_entry(
        symbol="TINY",
        side="SELL",
        entry_price=45.0,
        avg_volume=120_000.0,
        equity_usd=100_000.0,
        now_et=midday_et,
    )
    assert res_illiquid["allowed"] is False
    assert res_illiquid["rule"] == "MIN_SHORT_LIQUIDITY_FILTER"


def test_intraday_drawdown_kill_switch_and_round_trip_cap_with_alert(tmp_path):
    now_et = datetime.datetime(2026, 12, 15, 11, 30, tzinfo=ET_TZ)
    alerts_sent = []

    class _FakeDispatcher:
        def dispatch_risk_alert(self, **kwargs):
            alerts_sent.append(kwargs)
            return {"status": "DISPATCHED"}

    # 1. -2.0% realized drawdown trips breaker and dispatches CRITICAL alert
    ap_state = {}
    pf_drawdown = {
        "total_equity": 97_800.0,
        "initial_cash": 100_000.0,
        "closed_trades": [
            {"symbol": "NVDA", "net_realized_pnl": -2_200.0, "closed_at": now_et.isoformat()},
        ],
    }
    cb = evaluate_daily_circuit_breakers(
        pf_drawdown,
        ap_state=ap_state,
        desk_v2_cfg=DeskV2Config(intraday_drawdown_halt_pct=0.02),
        now_et=now_et,
        alert_dispatcher=_FakeDispatcher(),
    )
    assert cb["tripped"] is True
    assert any("REALIZED_DRAWDOWN_LIMIT" in t for t in cb["triggers"])
    assert len(alerts_sent) == 1
    assert alerts_sent[0]["severity"] == "CRITICAL"

    # 2. >3 round-trips for one symbol trips round-trip cap
    ap_state_rt = {}
    pf_rt = {
        "total_equity": 100_000.0,
        "closed_trades": [
            {"symbol": "MU", "net_realized_pnl": 50.0, "closed_at": now_et.isoformat()}
            for _ in range(4)
        ],
    }
    cb_rt = evaluate_daily_circuit_breakers(
        pf_rt,
        ap_state=ap_state_rt,
        desk_v2_cfg=DeskV2Config(max_entries_per_symbol_per_day=3),
        now_et=now_et,
        alert_dispatcher=_FakeDispatcher(),
    )
    assert cb_rt["tripped"] is True
    assert any("SYMBOL_ROUND_TRIP_CAP" in t for t in cb_rt["triggers"])

    # 3. AutoPortfolioManager halts new entries when drawdown breaker is active while still executing exits
    pf_file = tmp_path / "pf.json"
    pe = PaperTradingEngine(portfolio_file=str(pf_file), initial_capital=200_000.0, enforce_journal_gate=False)
    ok_open, _, _ = pe.execute_trade("ENPH", "Equities", "BUY", quantity=400.0, price=100.0)
    assert ok_open is True
    # Drop ENPH to $85 (-15% -> -$6,000 realized on $200k = -3.0% <= -2.0%)
    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "cfg.json"),
        state_path=str(tmp_path / "state.json"),
        log_path=str(tmp_path / "log.jsonl"),
        alert_dispatcher=_FakeDispatcher(),
    )
    mgr.update_config(AutoPilotConfig(
        enabled=True,
        allow_after_hours_paper=True,
        auto_deploy_cash=True,
        cash_reserve_usd=50_000.0,
        min_deploy_buffer_usd=25_000.0,
    ))
    nvda_df = _make_trend_ohlcv(90, start=100.0, drift=0.010, vol=0.008, seed=99)
    enph_df = _make_trend_ohlcv(60, start=100.0, drift=-0.005, vol=0.010, seed=5)
    res = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"ENPH": 85.0, "NVDA": float(nvda_df["Close"].iloc[-1])},
        intraday_ohlcv_override={"ENPH": enph_df, "NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
        now_et_override=now_et,
    )
    closes = [a for a in res["actions_taken"] if a["action"] == "CLOSE" and a["symbol"] == "ENPH"]
    opens = [a for a in res["actions_taken"] if a["action"] == "OPEN_LONG"]
    assert len(closes) == 1
    assert res["circuit_breaker_tripped"] is True
    assert opens == []


def test_post_exit_cooldown_and_eod_cutoff_block_entries_but_allow_exits(tmp_path, monkeypatch):
    now_et_cool = datetime.datetime(2026, 12, 15, 11, 30, tzinfo=ET_TZ)
    recent_exit = now_et_cool - datetime.timedelta(minutes=10)
    blocked_path = tmp_path / "blocked_trades.jsonl"

    engine = RiskBudgetEngine(
        config=DeskV2Config(post_exit_cooldown_minutes=20, eod_entry_cutoff_et="15:25"),
        blocked_trades_log_path=blocked_path,
    )
    res_cd = engine.evaluate_entry(
        symbol="NVDA",
        side="BUY",
        entry_price=150.0,
        atr14=3.0,
        equity_usd=100_000.0,
        circuit_breaker_state={
            "tripped": False,
            "round_trips_by_symbol": {"NVDA": 1},
            "last_exit_by_symbol": {"NVDA": recent_exit},
        },
        now_et=now_et_cool,
    )
    assert res_cd["allowed"] is False
    assert res_cd["rule"] == "POST_EXIT_COOLDOWN"

    # 15:26 ET weekday -> EOD cutoff blocks AutoPortfolioManager entries while executing stops
    now_eod = datetime.datetime(2026, 12, 15, 15, 26, tzinfo=ET_TZ)
    pf_file = tmp_path / "eod_pf.json"
    pe = PaperTradingEngine(portfolio_file=str(pf_file), initial_capital=200_000.0, enforce_journal_gate=False)
    pe.execute_trade("ENPH", "Equities", "BUY", quantity=100.0, price=100.0)

    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "cfg.json"),
        state_path=str(tmp_path / "state.json"),
        log_path=str(tmp_path / "log.jsonl"),
        blocked_trades_log_path=str(blocked_path),
    )
    mgr.update_config(AutoPilotConfig(
        enabled=True,
        allow_after_hours_paper=False,
        auto_deploy_cash=True,
        cash_reserve_usd=50_000.0,
        min_deploy_buffer_usd=25_000.0,
    ))
    nvda_df = _make_trend_ohlcv(90, start=100.0, drift=0.010, vol=0.008, seed=99)
    enph_df = _make_trend_ohlcv(60, start=100.0, drift=-0.005, vol=0.010, seed=5)
    res_eod = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=False,
        quotes_override={"ENPH": 85.0, "NVDA": float(nvda_df["Close"].iloc[-1])},
        intraday_ohlcv_override={"ENPH": enph_df, "NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
        now_et_override=now_eod,
    )
    assert res_eod["eod_cutoff_blocked"] is True
    assert len([a for a in res_eod["actions_taken"] if a["action"] == "CLOSE" and a["symbol"] == "ENPH"]) == 1
    assert [a for a in res_eod["actions_taken"] if a["action"] == "OPEN_LONG"] == []

    # 15:26 ET also blocks run_chart_strategy_cycle and fast_risk_daemon chart cycle
    chart_res = run_chart_strategy_cycle(paper_engine=pe, strict_cloud=False, now_utc=now_eod)
    assert chart_res["status"] == "BLOCKED_EOD_CUTOFF"

    monkeypatch.setattr(
        mgr,
        "run_slow_scan",
        lambda **kw: {
            "timestamp_et": now_eod.isoformat(),
            "market_open": True,
            "execution_enabled": True,
            "latency_ms": 10.0,
            "total_equity": 198_500.0,
            "cash_balance": 198_500.0,
            "unrealized_pnl": 0.0,
            "realized_pnl": -1500.0,
            "open_positions": 0,
            "actions_taken": [],
        },
    )
    daemon_step = run_daemon_iteration(
        mgr,
        last_slow_ts=0.0,
        ticks_count=0,
        started_at=now_eod.isoformat(),
        status_path=str(tmp_path / "daemon_status.json"),
        force_slow=True,
        now_et_override=now_eod,
    )
    assert daemon_step["status"]["chart_strategy_status"] == "BLOCKED_EOD_CUTOFF"


def test_alpaca_mirror_brk_normalization_and_standalone_stop_fallback():
    submitted_orders = []

    class _FakeBroker:
        is_configured = True

        @staticmethod
        def _normalize_alpaca_symbol(symbol: str) -> str:
            return "BRK.B" if symbol.upper() in ("BRK-B", "BRK") else symbol.upper()

        def get_positions(self):
            return []

        def get_orders(self, status="open"):
            return []

        def get_account(self):
            return {"equity_usd": 100_000.0, "cash_usd": 100_000.0, "buying_power_usd": 100_000.0}

        def submit_order(self, **kwargs):
            submitted_orders.append(kwargs)
            if kwargs.get("order_class") == "bracket":
                return False, "HTTP 422 bracket unsupported", {"error": "bracket unsupported"}
            return True, f"Submitted {kwargs.get('order_type')}", {"id": f"ord-{len(submitted_orders)}"}

        def close_position(self, symbol):
            return True, f"Closed {symbol}", {}

    cfg = AutoPilotConfig(use_alpaca_bracket_orders=True, max_deploy_equity_pct=0.08)
    ok, msg = AutoPortfolioManager._mirror_open_to_alpaca(
        symbol="BRK-B",
        side="BUY",
        spot_price=450.0,
        stop_loss_price=432.0,
        take_profit_price=495.0,
        cfg=cfg,
        broker=_FakeBroker(),
    )
    assert ok is True
    assert "Mandatory standalone stop submitted" in msg
    assert len(submitted_orders) == 3
    assert all(o["symbol"] == "BRK.B" for o in submitted_orders)
    assert submitted_orders[0]["order_class"] == "bracket"
    assert submitted_orders[1]["order_type"] == "market"
    assert submitted_orders[2]["order_type"] == "stop"
    assert submitted_orders[2]["side"] == "SELL"
    assert submitted_orders[2]["stop_price"] == pytest.approx(432.0)

    # _mirror_close_to_alpaca also normalizes BRK-B -> BRK.B
    closed_calls = []

    class _CloseBroker(_FakeBroker):
        def get_positions(self):
            return [{"symbol": "BRK.B"}]

        def close_position(self, symbol):
            closed_calls.append(symbol)
            return True, "Closed", {}

    ok_c, _ = AutoPortfolioManager._mirror_close_to_alpaca("BRK-B", broker=_CloseBroker())
    assert ok_c is True
    assert closed_calls == ["BRK.B"]


def test_blocked_trades_jsonl_readable_via_data_loader_and_hwm_hygiene(tmp_path):
    # Verify disciplined AutoPilotConfig defaults
    default_ap = AutoPilotConfig()
    assert default_ap.cash_reserve_pct == pytest.approx(0.10)
    assert default_ap.max_leverage_ratio == pytest.approx(1.0)
    assert default_ap.max_single_position_pct == pytest.approx(0.08)
    assert default_ap.max_new_entries_per_cycle == 2

    # Blocked trades log readable via tools/desk_data_loader.load_blocked_trades_log
    j_dir = tmp_path / "journal"
    j_dir.mkdir(parents=True)
    engine = RiskBudgetEngine(
        config=DeskV2Config(min_short_price_usd=10.0),
        blocked_trades_log_path=j_dir / "blocked_trades.jsonl",
    )
    midday_et = datetime.datetime(2026, 12, 15, 11, 0, tzinfo=ET_TZ)
    engine.evaluate_entry(
        symbol="LCID",
        side="SELL",
        entry_price=2.5,
        avg_volume=10_000_000.0,
        equity_usd=100_000.0,
        now_et=midday_et,
    )
    loaded = load_blocked_trades_log(journal_dir=j_dir)
    assert len(loaded) == 1
    assert loaded[0]["symbol"] == "LCID"
    assert loaded[0]["rule"] == "MIN_SHORT_PRICE_FILTER"
    assert "rejection_reason" in loaded[0]

    # HWM keying prefers trade_uuid then pid:opened_at, and migrate_auto_pilot_state prunes stale bare POS_xxxx
    p_uuid = {"position_id": "POS_0001", "trade_uuid": "uuid-123", "opened_at": "2026-12-15T10:00:00Z"}
    p_ts = {"position_id": "POS_0002", "opened_at": "2026-12-15T10:05:00Z"}
    assert get_position_hwm_key(p_uuid) == "uuid-123"
    assert get_position_hwm_key(p_ts) == "POS_0002:2026-12-15T10:05:00Z"

    migrated = migrate_auto_pilot_state(
        {"high_water_marks": {"POS_0001": 9.5, "POS_0099": 15.0, "uuid-123": 4.2}},
        open_positions=[p_uuid],
    )
    assert migrated["high_water_marks"] == {"uuid-123": 4.2}

    # TRAILING_LOCK must NOT trigger if current pnl_pct <= 1.0% even when peak >= activation
    ev = evaluate_position_risk_and_chart(
        {
            "position_id": "POS_LOW",
            "trade_uuid": "uuid-low",
            "symbol": "MU",
            "asset_class": "Equities",
            "side": "BUY",
            "quantity": 100.0,
            "entry_price": 100.0,
            "current_price": 100.5,
            "unrealized_pnl": 50.0,
            "unrealized_pnl_pct": 0.5,
        },
        {"rsi14": 55.0, "trend": "CONSOLIDATION", "macd_hist": 0.0},
        AutoPilotConfig(enable_trailing_stop=True, trailing_activation_pct=4.0, trailing_drawdown_pct=1.5),
        {"uuid-low": 5.0},
    )
    assert ev["trigger_type"] != "TRAILING_LOCK"
    assert ev["should_close"] is False

    # Macro index regime gate blocks strong counter-trend LONG when action="block"
    macro_eng = RiskBudgetEngine(
        config=DeskV2Config(enable_macro_regime_gate=True, macro_regime_action="block"),
        blocked_trades_log_path=j_dir / "blocked_trades.jsonl",
    )
    res_macro = macro_eng.evaluate_entry(
        symbol="JPM",
        side="BUY",
        entry_price=200.0,
        atr14=3.0,
        equity_usd=100_000.0,
        now_et=midday_et,
        macro_signals={
            "SPY": {"available": True, "trend": "DOWNTREND", "momentum_score": 22},
            "QQQ": {"available": True, "trend": "DOWNTREND", "momentum_score": 25},
        },
    )
    assert res_macro["allowed"] is False
    assert res_macro["rule"] == "MACRO_REGIME_COUNTERTREND"
    assert isinstance(SimpleNamespace(**res_macro), SimpleNamespace)


def test_beta_overrides_do_not_pollute_global_rolling_beta_cache():
    from tools.risk_budget import estimate_rolling_beta

    baseline_jpm = estimate_rolling_beta("JPM")
    assert estimate_rolling_beta("JPM", beta_overrides={"JPM": -2.5}) == pytest.approx(-2.5)
    assert estimate_rolling_beta("JPM") == pytest.approx(baseline_jpm)


def test_intraday_macro_rally_blocks_shorts_stop_loss_same_day_lock_and_liquidity_cap(tmp_path):
    from tools.auto_portfolio_manager import AutoPilotConfig, AutoPortfolioManager, _estimate_tca_roundtrip_pct

    now_et = datetime.datetime(2026, 12, 17, 11, 30, tzinfo=ET_TZ)
    cfg = DeskV2Config(
        enable_macro_regime_gate=True,
        macro_regime_action="block",
        max_entries_per_symbol_per_day=3,
        max_vol_participation_pct=0.02,
    )
    eng = RiskBudgetEngine(config=cfg, blocked_trades_log_path=tmp_path / "blocked.jsonl")

    # 1. Intraday SPY +3.0% / QQQ +4.1% rally blocks counter-trend SHORT even if daily trend lagged
    res_macro = eng.evaluate_entry(
        symbol="ACI",
        side="SELL",
        entry_price=10.15,
        atr14=0.25,
        avg_volume=6_800_000.0,
        equity_usd=1_000_000.0,
        now_et=now_et,
        macro_signals={
            "SPY": {"available": True, "trend": "BEARISH_PULLBACK", "momentum_score": 45, "intraday_change_pct": 3.06},
            "QQQ": {"available": True, "trend": "BEARISH_PULLBACK", "momentum_score": 48, "intraday_change_pct": 4.14},
        },
    )
    assert res_macro["allowed"] is False
    assert res_macro["rule"] == "MACRO_REGIME_COUNTERTREND"

    # 2. Same-day stop-loss locks out re-entry even before max_entries_per_symbol_per_day
    cb = evaluate_daily_circuit_breakers(
        {
            "total_equity": 995_000.0,
            "closed_trades": [
                {
                    "symbol": "ENPH",
                    "net_realized_pnl": -2_093.0,
                    "closed_at": (now_et - datetime.timedelta(minutes=30)).isoformat(),
                    "close_reason": "STOP_LOSS_TRIGGERED ($21.37)",
                }
            ],
        },
        ap_state={},
        desk_v2_cfg=cfg,
        now_et=now_et,
    )
    assert "ENPH" in cb["stopped_out_symbols_today"]
    res_lock = eng.evaluate_entry(
        symbol="ENPH",
        side="SELL",
        entry_price=21.25,
        atr14=0.50,
        avg_volume=4_000_000.0,
        equity_usd=995_000.0,
        circuit_breaker_state=cb,
        now_et=now_et,
    )
    assert res_lock["allowed"] is False
    assert res_lock["rule"] == "STOP_LOSS_SAME_DAY_LOCK"

    # 3. 1-minute liquidity participation cap bounds share size on lower-ADV names
    res_liq = eng.evaluate_entry(
        symbol="HNI",
        side="SELL",
        entry_price=47.0,
        atr14=0.70,
        avg_volume=600_000.0,  # 1m vol ~ 1,538 sh -> 8% cap = 123 sh ($5,781)
        equity_usd=1_000_000.0,
        now_et=now_et,
        min_order_usd=1_000.0,
    )
    assert res_liq["allowed"] is True
    assert res_liq["shares"] <= 123

    # 4. TCA roundtrip estimate reflects higher friction for thin stocks vs mega-caps
    aapl_tca = _estimate_tca_roundtrip_pct(spot_price=326.0, avg_volume=41_000_000.0, sigma_daily=0.015, side="BUY")
    mrp_tca = _estimate_tca_roundtrip_pct(spot_price=22.0, avg_volume=1_770_000.0, sigma_daily=0.025, side="SELL")
    assert mrp_tca > aapl_tca

    # 5. Alpaca mirror scales down oversized local-NAV qty when Alpaca account has smaller buying power
    submitted = []

    class _SmallAlpaca:
        is_configured = True
        def get_positions(self):
            return []
        def get_orders(self, status="open"):
            return []
        def get_account(self):
            return {"equity_usd": 96_000.0, "cash_usd": 96_000.0, "buying_power_usd": 33_000.0}
        def submit_order(self, **kw):
            submitted.append(kw)
            return True, "OK", {"id": "ord-scaled", "client_order_id": "cid-scaled"}

    ok_ap, _, meta_ap = AutoPortfolioManager._mirror_open_to_alpaca_with_meta(
        symbol="MRP",
        side="SELL",
        spot_price=22.0,
        stop_loss_price=22.8,
        take_profit_price=20.8,
        cfg=AutoPilotConfig(use_alpaca_bracket_orders=True, max_deploy_equity_pct=0.08),
        quantity=3561,  # $78.3k local qty > $33k Alpaca BP
        broker=_SmallAlpaca(),
    )
    assert ok_ap is True
    assert meta_ap["broker_sync_status"] == "SYNCED"
    assert submitted[0]["quantity"] < 3561
    assert submitted[0]["quantity"] * 22.0 <= 33_000.0 * 0.85


