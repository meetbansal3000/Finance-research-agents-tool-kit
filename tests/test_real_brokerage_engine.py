import datetime
from zoneinfo import ZoneInfo
import pandas as pd
import pytest

from tools.paper_trading import PaperTradingEngine
from tools.fill_model import RealisticFillModel


ET_TZ = ZoneInfo("America/New_York")
OPEN_TUE_ET = datetime.datetime(2026, 11, 24, 11, 0, tzinfo=ET_TZ)
OPEN_WED_ET = datetime.datetime(2026, 11, 25, 11, 0, tzinfo=ET_TZ)
CLOSED_SAT_ET = datetime.datetime(2026, 11, 28, 11, 0, tzinfo=ET_TZ)


def _make_engine(tmp_path, initial_cash=100000.0, real_brokerage_mode=True):
    return PaperTradingEngine(
        portfolio_file=str(tmp_path / "pf.json"),
        initial_capital=initial_cash,
        enforce_journal_gate=False,
        journal_csv_path=str(tmp_path / "journal.csv"),
        real_brokerage_mode=real_brokerage_mode,
    )


def test_real_brokerage_entry_and_exit_tca_deductions(tmp_path):
    engine = _make_engine(tmp_path, initial_cash=100000.0, real_brokerage_mode=True)
    ok, msg, pos = engine.execute_trade(
        symbol="AAPL",
        asset_class="Equities",
        side="BUY",
        quantity=100.0,
        price=200.0,
        current_time=OPEN_TUE_ET,
    )
    assert ok is True
    assert pos["position_id"].startswith("POS_")
    entry_tca = float(pos["tca"]["total_friction_usd"])
    assert entry_tca > 0.0
    assert pos["cost_basis"] > 20000.0

    c_ok, c_msg, ct = engine.close_position(pos["position_id"], exit_price=210.0, reason="Take Profit")
    assert c_ok is True
    exit_tca = float(ct["exit_tca_friction_usd"])
    assert exit_tca > 0.0
    assert float(ct["realized_pnl"]) < 1000.0
    assert float(ct["realized_pnl"]) < float(ct["gross_realized_pnl"])

    state = engine.load_portfolio()
    assert state["total_tca_paid_usd"] == pytest.approx(round(entry_tca + exit_tca, 2), abs=0.02)


def test_off_hours_equity_queues_pending_open_while_crypto_trades_24_7(tmp_path):
    engine = _make_engine(tmp_path, initial_cash=100000.0, real_brokerage_mode=True)

    ok_eq, msg_eq, ord_eq = engine.execute_trade(
        symbol="NVDA",
        asset_class="Equities",
        side="BUY",
        quantity=20.0,
        price=150.0,
        current_time=CLOSED_SAT_ET,
    )
    assert ok_eq is True
    assert msg_eq.startswith("🕒 PENDING_OPEN")
    assert ord_eq["status"] == "PENDING_OPEN"

    ok_cr, msg_cr, pos_cr = engine.execute_trade(
        symbol="BTC-USD",
        asset_class="Crypto",
        side="BUY",
        quantity=0.1,
        price=90000.0,
        current_time=CLOSED_SAT_ET,
    )
    assert ok_cr is True
    assert pos_cr["asset_class"] == "Crypto"
    assert pos_cr["position_id"].startswith("POS_")

    st1 = engine.load_portfolio()
    assert len(st1["open_orders"]) == 1
    assert len(st1["positions"]) == 1
    assert st1["reserved_cash"] > 3000.0
    assert st1["buying_power"] == pytest.approx(st1["cash_balance"] - st1["reserved_cash"], abs=0.01)

    # Opening US market session fills the PENDING_OPEN Equity order automatically
    st2 = engine.mark_to_market(quotes={"NVDA": 152.0, "BTC-USD": 91000.0}, current_time=OPEN_TUE_ET)
    assert len(st2["open_orders"]) == 0
    assert st2["reserved_cash"] == 0.0
    assert len(st2["positions"]) == 2
    nvda_pos = next(p for p in st2["positions"] if p["symbol"] == "NVDA")
    assert nvda_pos["entry_price"] >= 152.0


def test_limit_and_stop_orders_queue_cross_and_cancel(tmp_path):
    engine = _make_engine(tmp_path, initial_cash=100000.0, real_brokerage_mode=True)

    # Limit BUY below market -> WORKING
    ok_lim, msg_lim, ord_lim = engine.execute_trade(
        symbol="MSFT",
        asset_class="Equities",
        side="BUY",
        quantity=10.0,
        price=400.0,
        order_type="limit",
        limit_price=380.0,
        current_time=OPEN_TUE_ET,
    )
    assert ok_lim is True
    assert ord_lim["status"] == "WORKING"

    # Stop SELL below market -> WORKING
    ok_stp, msg_stp, ord_stp = engine.execute_trade(
        symbol="AMD",
        asset_class="Equities",
        side="SELL",
        quantity=15.0,
        price=140.0,
        order_type="stop",
        stop_price=125.0,
        current_time=OPEN_TUE_ET,
    )
    assert ok_stp is True
    assert ord_stp["status"] == "WORKING"

    # Cancel AMD stop order -> frees order book slot cleanly
    c_ok, _ = engine.cancel_order(ord_stp["order_id"])
    assert c_ok is True
    assert len(engine.load_portfolio()["open_orders"]) == 1

    # Market stays above MSFT 380 limit -> still working
    st_hold = engine.mark_to_market(quotes={"MSFT": 390.0}, current_time=OPEN_TUE_ET)
    assert len(st_hold["open_orders"]) == 1
    assert len(st_hold["positions"]) == 0

    # Market drops across MSFT 380 limit -> fills cleanly
    st_fill = engine.mark_to_market(quotes={"MSFT": 375.0}, current_time=OPEN_TUE_ET)
    assert len(st_fill["open_orders"]) == 0
    assert len(st_fill["positions"]) == 1
    assert st_fill["positions"][0]["symbol"] == "MSFT"


def test_stop_loss_and_take_profit_brackets_trigger_on_mtm(tmp_path):
    engine = _make_engine(tmp_path, initial_cash=100000.0, real_brokerage_mode=True)

    ok1, _, p_sl = engine.execute_trade(
        symbol="NVDA",
        asset_class="Equities",
        side="BUY",
        quantity=10.0,
        price=150.0,
        stop_loss_price=140.0,
        take_profit_price=180.0,
        current_time=OPEN_TUE_ET,
    )
    ok2, _, p_tp = engine.execute_trade(
        symbol="GOOGL",
        asset_class="Equities",
        side="BUY",
        quantity=10.0,
        price=180.0,
        stop_loss_price=160.0,
        take_profit_price=200.0,
        current_time=OPEN_TUE_ET,
    )
    assert ok1 and ok2

    # Price inside bracket -> both stay open
    st_mid = engine.mark_to_market(quotes={"NVDA": 152.0, "GOOGL": 185.0}, current_time=OPEN_TUE_ET)
    assert len(st_mid["positions"]) == 2

    # NVDA hits SL ($138 <= $140), GOOGL hits TP ($205 >= $200)
    st_trig = engine.mark_to_market(quotes={"NVDA": 138.0, "GOOGL": 205.0}, current_time=OPEN_TUE_ET)
    assert len(st_trig["positions"]) == 0
    assert len(st_trig["closed_trades"]) == 2
    reasons = {ct["symbol"]: ct["close_reason"] for ct in st_trig["closed_trades"]}
    assert "STOP_LOSS_TRIGGERED" in reasons["NVDA"]
    assert "TAKE_PROFIT_TRIGGERED" in reasons["GOOGL"]
    assert any(ev.get("event") == "BRACKET_EXIT" for ev in st_trig["brokerage_events"])


def test_short_borrow_fee_daily_idempotency_and_regt_liquidation(tmp_path):
    engine = _make_engine(tmp_path, initial_cash=100000.0, real_brokerage_mode=True)
    ok, _, pos = engine.execute_trade(
        symbol="TSLA",
        asset_class="Equities",
        side="SELL",
        quantity=100.0,
        price=200.0,
        current_time=OPEN_TUE_ET,
    )
    assert ok is True

    # Force last_borrow_date = yesterday relative to OPEN_WED_ET to verify 1-day borrow accrual idempotency
    raw = engine.load_portfolio()
    raw["positions"][0]["opened_at"] = OPEN_TUE_ET.isoformat()
    raw["positions"][0]["last_borrow_date"] = OPEN_TUE_ET.date().isoformat()
    engine.save_portfolio(raw)

    st_wed_1 = engine.mark_to_market(quotes={"TSLA": 200.0}, current_time=OPEN_WED_ET)
    fee_1 = st_wed_1["total_borrow_fees_usd"]
    expected_fee = round((100.0 * 200.0) * (RealisticFillModel.DEFAULT_ANNUAL_BORROW_RATE / 360.0), 2)
    assert fee_1 == pytest.approx(expected_fee, abs=0.02)

    # Calling MTM again on the SAME day must NOT double-charge borrow fee
    cash_before_second = st_wed_1["cash_balance"]
    st_wed_2 = engine.mark_to_market(quotes={"TSLA": 200.0}, current_time=OPEN_WED_ET)
    assert st_wed_2["total_borrow_fees_usd"] == pytest.approx(fee_1, abs=1e-6)
    assert st_wed_2["cash_balance"] == pytest.approx(cash_before_second, abs=1e-6)

    # Massive short squeeze -> acct_eq_in_pos < 30% of short_val triggers Reg-T forced buy-in
    st_squeeze = engine.mark_to_market(quotes={"TSLA": 320.0}, current_time=OPEN_WED_ET)
    assert len(st_squeeze["positions"]) == 0
    assert len(st_squeeze["closed_trades"]) == 1
    assert "MARGIN_CALL_FORCED_BUYIN" in st_squeeze["closed_trades"][0]["close_reason"]


def test_option_expiry_itm_vs_otm_worthless_settlement(tmp_path):
    engine = _make_engine(tmp_path, initial_cash=100000.0, real_brokerage_mode=True)

    ok_itm, _, p_itm = engine.execute_trade(
        symbol="AAPL",
        asset_class="Options",
        side="BUY",
        quantity=1.0,
        price=15.0,
        multiplier=100.0,
        contract_symbol="AAPL_ITM",
        option_meta={"underlying": "AAPL", "expiration": "2026-11-27", "strike": 190.0, "option_type": "call"},
        current_time=OPEN_TUE_ET,
    )
    ok_otm, _, p_otm = engine.execute_trade(
        symbol="AAPL",
        asset_class="Options",
        side="BUY",
        quantity=1.0,
        price=2.0,
        multiplier=100.0,
        contract_symbol="AAPL_OTM",
        option_meta={"underlying": "AAPL", "expiration": "2026-11-27", "strike": 250.0, "option_type": "call"},
        current_time=OPEN_TUE_ET,
    )
    assert ok_itm and ok_otm

    st = engine.mark_to_market(quotes={"AAPL": 210.0}, current_time=CLOSED_SAT_ET)
    assert len(st["positions"]) == 0
    by_sym = {ct["contract_symbol"]: ct for ct in st["closed_trades"]}
    assert by_sym["AAPL_ITM"]["close_reason"] == "OPTION_EXPIRED_ITM"
    assert by_sym["AAPL_ITM"]["exit_price"] == pytest.approx(20.0, abs=0.05)
    assert by_sym["AAPL_OTM"]["close_reason"] == "OPTION_EXPIRED_WORTHLESS"
    assert by_sym["AAPL_OTM"]["exit_price"] == 0.0
    assert by_sym["AAPL_OTM"]["realized_pnl"] < 0.0


def test_corporate_actions_dividends_and_splits_idempotent(tmp_path, monkeypatch):
    engine = _make_engine(tmp_path, initial_cash=100000.0, real_brokerage_mode=True)
    ok, _, pos = engine.execute_trade(
        symbol="MSFT",
        asset_class="Equities",
        side="BUY",
        quantity=50.0,
        price=100.0,
        current_time=OPEN_TUE_ET,
    )
    assert ok is True

    # Backdate opened_at so ex-dividend & split dates after opened_at apply cleanly
    raw = engine.load_portfolio()
    raw["positions"][0]["opened_at"] = "2026-11-01T10:00:00-05:00"
    engine.save_portfolio(raw)

    class _FakeTicker:
        def __init__(self, sym):
            self.dividends = pd.Series([1.50], index=pd.to_datetime(["2026-11-15"]))
            self.splits = pd.Series([2.0], index=pd.to_datetime(["2026-11-20"]))

    monkeypatch.setattr("tools.paper_trading.yf.Ticker", _FakeTicker)
    monkeypatch.setattr(engine, "_batch_fetch_live_quotes", lambda positions, open_orders=None: {"MSFT": 55.0})

    cash_before = engine.load_portfolio()["cash_balance"]
    st1 = engine.mark_to_market(quotes=None, current_time=CLOSED_SAT_ET)
    assert st1["positions"][0]["quantity"] == pytest.approx(100.0, abs=1e-4)
    assert st1["total_dividends_net_usd"] == pytest.approx(75.0, abs=0.01)
    assert st1["cash_balance"] == pytest.approx(cash_before + 75.0, abs=0.01)

    # Re-running MTM must NOT double-credit dividends or double-apply the 2:1 split
    st2 = engine.mark_to_market(quotes=None, current_time=CLOSED_SAT_ET)
    assert st2["positions"][0]["quantity"] == pytest.approx(100.0, abs=1e-4)
    assert st2["total_dividends_net_usd"] == pytest.approx(75.0, abs=0.01)
    assert st2["cash_balance"] == pytest.approx(cash_before + 75.0, abs=0.01)


def test_futures_maintenance_margin_forced_liquidation(tmp_path):
    engine = _make_engine(tmp_path, initial_cash=200000.0, real_brokerage_mode=True)
    ok, _, pos = engine.execute_trade(
        symbol="ES=F",
        asset_class="Futures",
        side="BUY",
        quantity=2.0,
        price=6000.0,
        multiplier=50.0,
        margin_per_unit=15000.0,
        maintenance_margin_per_unit=12000.0,
        current_time=OPEN_TUE_ET,
    )
    assert ok is True

    # Small adverse move (-$4,000 unrealized -> $26,000 equity > $24,000 maint): stays open
    st_ok = engine.mark_to_market(quotes={"ES=F": 5960.0}, current_time=OPEN_TUE_ET)
    assert len(st_ok["positions"]) == 1

    # Breach move (-$8,000 unrealized -> $22,000 equity < $24,000 maint): forced liquidation
    st_liq = engine.mark_to_market(quotes={"ES=F": 5920.0}, current_time=OPEN_TUE_ET)
    assert len(st_liq["positions"]) == 0
    assert len(st_liq["closed_trades"]) == 1
    assert "FORCED_MARGIN_LIQUIDATION" in st_liq["closed_trades"][0]["close_reason"]


def test_working_order_exception_preserves_and_rejects_after_three_attempts(tmp_path, monkeypatch):
    engine = _make_engine(tmp_path, initial_cash=100000.0, real_brokerage_mode=True)
    ok_q, _, ord_rec = engine.execute_trade(
        symbol="NVDA",
        asset_class="Equities",
        side="BUY",
        quantity=10.0,
        price=150.0,
        current_time=CLOSED_SAT_ET,
    )
    assert ok_q is True
    oid = ord_rec["order_id"]

    # Direct execute_trade with exclude_order_id does not self-block on duplicate symbol
    ok_excl, _, _ = engine.execute_trade(
        symbol="NVDA",
        asset_class="Equities",
        side="BUY",
        quantity=10.0,
        price=150.0,
        current_time=CLOSED_SAT_ET,
        exclude_order_id=oid,
    )
    assert ok_excl is True
    # Remove the extra order so only oid remains
    pf = engine.load_portfolio()
    pf["open_orders"] = [o for o in pf["open_orders"] if o["order_id"] == oid]
    engine._sync_portfolio_totals(pf)
    engine.save_portfolio(pf)

    def _boom(*args, **kwargs):
        raise RuntimeError("transient fill error")

    monkeypatch.setattr(engine, "execute_trade", _boom)

    st1 = engine.mark_to_market(quotes={"NVDA": 151.0}, current_time=OPEN_TUE_ET)
    assert len(st1["open_orders"]) == 1
    assert st1["open_orders"][0]["order_id"] == oid
    assert st1["open_orders"][0]["fill_attempts"] == 1
    assert st1["open_orders"][0]["last_error"] == "transient fill error"
    assert any(ev["event"] == "WORKING_ORDER_DEFERRED" for ev in st1["last_lifecycle_events"])

    st2 = engine.mark_to_market(quotes={"NVDA": 151.0}, current_time=OPEN_TUE_ET)
    assert len(st2["open_orders"]) == 1
    assert st2["open_orders"][0]["fill_attempts"] == 2

    st3 = engine.mark_to_market(quotes={"NVDA": 151.0}, current_time=OPEN_TUE_ET)
    assert len(st3["open_orders"]) == 0
    rej = [ev for ev in st3["last_lifecycle_events"] if ev["event"] == "WORKING_ORDER_REJECTED"]
    assert len(rej) == 1
    assert rej[0]["fill_attempts"] == 3
    assert rej[0]["status"] == "REJECTED"


def test_long_and_short_round_trip_cash_conservation(tmp_path):
    cases = [
        ("Equities", 1.0, 1000.0, 50.12, 48.37),
        ("Equities", 1.0, 53.0, 123.45, 131.11),
        ("Options", 100.0, 5.0, 4.20, 3.10),
        ("Options", 100.0, 10.0, 5.50, 6.20),
    ]
    for idx, (ac, mult, qty, p_in, p_out) in enumerate(cases):
        for side in ("BUY", "SELL"):
            pf_file = tmp_path / f"pf_cons_{idx}_{side}.json"
            engine = PaperTradingEngine(
                portfolio_file=str(pf_file),
                initial_capital=100000.0,
                enforce_journal_gate=False,
                journal_csv_path=str(tmp_path / f"j_{idx}_{side}.csv"),
                real_brokerage_mode=True,
            )
            cash_before = engine.load_portfolio()["cash_balance"]
            ok, _, pos = engine.execute_trade(
                symbol="AAPL",
                asset_class=ac,
                side=side,
                quantity=qty,
                price=p_in,
                multiplier=mult,
                apply_tca_to_cost_basis=True,
                current_time=OPEN_TUE_ET,
            )
            assert ok is True
            c_ok, _, ct = engine.close_position(
                pos["position_id"],
                exit_price=p_out,
                apply_tca=True,
                current_time=OPEN_TUE_ET,
            )
            assert c_ok is True
            final_pf = engine.load_portfolio()
            cash_after = final_pf["cash_balance"]
            assert abs((cash_after - cash_before) - ct["net_realized_pnl"]) <= 0.02
            assert abs((final_pf["initial_cash"] + final_pf["total_realized_pnl"]) - cash_after) <= 0.02
