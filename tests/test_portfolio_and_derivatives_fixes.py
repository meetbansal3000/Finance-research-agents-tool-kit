from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from tools.paper_trading import PaperTradingEngine
from tools.multi_asset_data import MultiAssetDataEngine


@pytest.fixture
def isolated_engine(tmp_path):
    """Create a fresh PaperTradingEngine backed by a temporary portfolio JSON."""
    pf = tmp_path / "paper_portfolio.json"
    eng = PaperTradingEngine(portfolio_file=str(pf), enforce_journal_gate=False)
    eng.reset_portfolio(initial_cash=100000.0)
    return eng


def test_portfolio_totals_invested_and_realized_loss_return(isolated_engine):
    # Buy 10 shares of AAPL at $150.00
    ok, msg, trade_rec = isolated_engine.execute_trade(
        symbol="AAPL",
        asset_class="Equities",
        side="BUY",
        quantity=10,
        price=150.0,
        strategy_type="Long Equity",
        multiplier=1.0,
    )
    assert ok, msg
    pos_id = trade_rec["position_id"]

    state = isolated_engine.load_portfolio()
    expected_cb = state["positions"][0]["cost_basis"]
    assert state["total_invested"] == pytest.approx(expected_cb, rel=1e-4)
    assert expected_cb == pytest.approx(1500.0, rel=0.02)

    # Mark-to-market at $165.00 -> positive unrealized P&L
    mtm = isolated_engine.mark_to_market(quotes={"AAPL": 165.0})
    assert mtm["total_invested"] == pytest.approx(expected_cb, rel=1e-4)
    assert mtm["total_open_value"] == pytest.approx(1650.0, rel=1e-4)
    assert mtm["total_unrealized_pnl"] == pytest.approx(1650.0 - expected_cb, rel=1e-4)
    assert mtm["net_return_dollar"] == pytest.approx(mtm["total_equity"] - 100000.0, rel=1e-4)

    # Close position at $140.00 -> realized loss around -$100
    ok_c, msg_c, closed = isolated_engine.close_position(pos_id, exit_price=140.0)
    assert ok_c, msg_c
    assert closed["realized_pnl"] < 0
    assert closed["realized_pnl"] == pytest.approx(1400.0 - expected_cb, abs=10.0)

    after = isolated_engine.load_portfolio()
    assert after["total_invested"] == 0.0
    assert len(after["positions"]) == 0
    assert after["total_realized_pnl"] == pytest.approx(closed["realized_pnl"], rel=1e-4)


def test_option_mtm_never_overwritten_by_underlying_equity_price(isolated_engine):
    # Enter 1 NVDA Call option contract at $5.20 ($520 outlay with multiplier 100)
    ok, msg, _ = isolated_engine.execute_trade(
        symbol="NVDA",
        asset_class="Options",
        side="BUY",
        quantity=1,
        price=5.20,
        strategy_type="Long Call",
        multiplier=100.0,
        contract_symbol="NVDA261218C00150000",
        option_meta={
            "underlying": "NVDA",
            "expiration": "2026-12-18",
            "strike": 150.0,
            "option_type": "call",
            "volatility": 0.45,
            "risk_free_rate": 0.045,
        },
    )
    assert ok, msg

    # Patch yfinance option_chain failure so _resolve_position_live_price falls back to BS / entry price
    with patch("yfinance.Ticker", side_effect=RuntimeError("offline")):
        mtm = isolated_engine.mark_to_market(quotes={"NVDA": 195.0})

    pos = mtm["positions"][0]
    # Crucial check: option current_price must NEVER jump to equity spot $195.00
    assert pos["current_price"] < 60.0
    assert pos["contract_symbol"] == "NVDA261218C00150000"


def test_futures_mtm_normalizes_ticker_and_uses_history_fallback(isolated_engine):
    ok, msg, _ = isolated_engine.execute_trade(
        symbol="CL=F",
        asset_class="Futures",
        side="BUY",
        quantity=1,
        price=80.0,
        strategy_type="Futures BUY",
        multiplier=1000.0,
        margin_per_unit=7200.0,
    )
    assert ok, msg

    mtm = isolated_engine.mark_to_market(quotes={"CL=F": 82.0})
    pos = mtm["positions"][0]
    assert pos["current_price"] == pytest.approx(82.0)
    assert pos["unrealized_pnl"] == pytest.approx((82.0 - pos["entry_price"]) * 1000.0, rel=1e-3)


def test_multi_asset_futures_quotes_history_fallback_and_aliases():
    engine = MultiAssetDataEngine(cache_ttl_seconds=0)

    mock_ticker = MagicMock()
    # Simulate missing fast_info values
    mock_fi = MagicMock()
    mock_fi.last_price = None
    mock_fi.previous_close = None
    mock_ticker.fast_info = mock_fi
    mock_ticker.history.return_value = pd.DataFrame({"Close": [81.50, 83.25]})

    with patch("tools.multi_asset_data.yf.Ticker", return_value=mock_ticker):
        quotes = engine.get_futures_quotes(["CL=F"], force_refresh=True)

    assert len(quotes) == 1
    q = quotes[0]
    assert q["symbol"] == "CL=F"
    assert q["last_price"] == pytest.approx(83.25)
    assert q["price"] == pytest.approx(83.25)
    assert q["multiplier"] == pytest.approx(1000.0)
    assert q["initial_margin"] == pytest.approx(7200.0)
    assert q["change_pct"] == pytest.approx(((83.25 - 81.50) / 81.50) * 100.0, abs=0.05)


def test_multi_asset_options_chain_off_hours_iv_fallback():
    engine = MultiAssetDataEngine(cache_ttl_seconds=0)

    calls_df = pd.DataFrame([
        {
            "contractSymbol": "NVDA261218C00150000",
            "strike": 150.0,
            "bid": 4.9,
            "ask": 5.1,
            "lastPrice": 5.0,
            "volume": 120,
            "openInterest": 1500,
            "impliedVolatility": 0.0,  # Off-hours Yahoo zero IV
            "inTheMoney": False,
        }
    ])
    puts_df = pd.DataFrame([
        {
            "contractSymbol": "NVDA261218P00150000",
            "strike": 150.0,
            "bid": 4.8,
            "ask": 5.0,
            "lastPrice": 4.9,
            "volume": 80,
            "openInterest": 1200,
            "impliedVolatility": 0.0,
            "inTheMoney": False,
        }
    ])
    mock_opt = MagicMock()
    mock_opt.calls = calls_df
    mock_opt.puts = puts_df

    mock_fi = MagicMock()
    mock_fi.last_price = 150.0
    mock_fi.previous_close = 149.0

    mock_ticker = MagicMock()
    mock_ticker.options = ["2026-12-18"]
    mock_ticker.fast_info = mock_fi
    mock_ticker.option_chain.return_value = mock_opt
    # Realized 1mo history so fallback IV computes realistically > 0
    mock_ticker.history.return_value = pd.DataFrame(
        {"Close": [140.0, 142.5, 141.0, 145.0, 144.0, 148.0, 147.0, 150.0]}
    )

    with patch("tools.multi_asset_data.yf.Ticker", return_value=mock_ticker):
        chain = engine.get_options_chain("NVDA", force_refresh=True)

    assert chain["ticker"] == "NVDA"
    assert chain["atm_strike"] == pytest.approx(150.0)
    assert chain["atm_iv_pct"] > 5.0
    assert chain["calls_count"] == 1
