"""Unit tests for Kite-CLI-derived safety guards & India/US isolation in AutoPortfolioManager."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from tools.auto_portfolio_manager import (
    AutoPilotConfig,
    AutoPortfolioManager,
    _is_ambiguous_broker_error,
    _is_india_market_symbol,
    _is_us_tradable_symbol,
    validate_order_preflight,
)


class _FakeAlpacaBroker:
    def __init__(
        self,
        *,
        configured: bool = True,
        bracket_result: Tuple[bool, str, Dict[str, Any]] = (True, "ok", {"id": "ord-1"}),
        market_result: Tuple[bool, str, Dict[str, Any]] = (True, "ok", {"id": "ord-m"}),
        positions_seq: Optional[List[List[Dict[str, Any]]]] = None,
        orders_seq: Optional[List[List[Dict[str, Any]]]] = None,
        raise_on_recon: bool = False,
    ) -> None:
        self.is_configured = configured
        self.bracket_result = bracket_result
        self.market_result = market_result
        self.positions_seq = list(positions_seq or [[]])
        self.orders_seq = list(orders_seq or [[]])
        self.raise_on_recon = raise_on_recon
        self.submit_calls: List[Dict[str, Any]] = []
        self._pos_idx = 0
        self._ord_idx = 0

    @staticmethod
    def _normalize_alpaca_symbol(sym: str) -> str:
        return str(sym or "").strip().upper().replace("-", ".")

    def get_account(self) -> Dict[str, Any]:
        return {"equity_usd": 100000.0, "cash_usd": 80000.0, "buying_power_usd": 80000.0}

    def get_positions(self) -> List[Dict[str, Any]]:
        if self.raise_on_recon and self._pos_idx > 0:
            raise RuntimeError("network unreachable")
        idx = min(self._pos_idx, len(self.positions_seq) - 1)
        self._pos_idx += 1
        return list(self.positions_seq[idx])

    def get_orders(self, status: str = "open") -> List[Dict[str, Any]]:
        if self.raise_on_recon and self._ord_idx > 0:
            raise RuntimeError("network unreachable")
        idx = min(self._ord_idx, len(self.orders_seq) - 1)
        self._ord_idx += 1
        return list(self.orders_seq[idx])

    def submit_order(self, **kwargs: Any) -> Tuple[bool, str, Dict[str, Any]]:
        self.submit_calls.append(kwargs)
        if kwargs.get("order_class") == "bracket":
            return self.bracket_result
        return self.market_result


def test_india_symbols_strictly_isolated_from_us_autopilot() -> None:
    for sym in ("NSE:INFY", "BSE:SBIN", "NFO:NIFTY26OCT25000CE", "TCS.NS", "RELIANCE.BO", "^NSEI", "NSE:LT"):
        assert _is_india_market_symbol(sym) is True
        assert _is_us_tradable_symbol(sym) is False
        ok, err = validate_order_preflight(sym, "BUY", 10, 1500.0, 1400.0, 1700.0)
        assert ok is False
        assert "Indian markets" in err

    for us_sym in ("AAPL", "NVDA", "BRK-B", "SPY"):
        assert _is_india_market_symbol(us_sym) is False
        assert _is_us_tradable_symbol(us_sym) is True


def test_preflight_catches_inverted_bracket_prices() -> None:
    ok_buy_sl, _ = validate_order_preflight("AAPL", "BUY", 10, 200.0, stop_loss_price=210.0, take_profit_price=240.0)
    assert ok_buy_sl is False

    ok_buy_tp, _ = validate_order_preflight("AAPL", "BUY", 10, 200.0, stop_loss_price=180.0, take_profit_price=195.0)
    assert ok_buy_tp is False

    ok_short, _ = validate_order_preflight("AAPL", "SELL", 10, 200.0, stop_loss_price=220.0, take_profit_price=170.0)
    assert ok_short is True


def test_mirror_skips_indian_symbol_without_calling_alpaca() -> None:
    fake = _FakeAlpacaBroker()
    ok, msg, meta = AutoPortfolioManager._mirror_open_to_alpaca_with_meta(
        symbol="NSE:INFY",
        side="BUY",
        spot_price=1500.0,
        stop_loss_price=1400.0,
        take_profit_price=1700.0,
        cfg=AutoPilotConfig(),
        quantity=5,
        broker=fake,
    )
    assert ok is False
    assert meta["broker_sync_status"] == "SKIPPED_NON_US_SYMBOL"
    assert fake.submit_calls == []


def test_mirror_dry_run_mode_previews_without_submitting() -> None:
    fake = _FakeAlpacaBroker()
    cfg = AutoPilotConfig(dry_run_mode=True)
    ok, msg, meta = AutoPortfolioManager._mirror_open_to_alpaca_with_meta(
        symbol="AAPL",
        side="BUY",
        spot_price=200.0,
        stop_loss_price=180.0,
        take_profit_price=240.0,
        cfg=cfg,
        quantity=5,
        broker=fake,
    )
    assert ok is True
    assert "DRY_RUN" in msg
    assert meta["broker_sync_status"] == "DRY_RUN"
    assert meta["dry_run"] is True
    assert fake.submit_calls == []


def test_ambiguous_bracket_timeout_reconciles_instead_of_double_ordering() -> None:
    assert _is_ambiguous_broker_error("HTTP 504 Gateway Timeout") is True
    assert _is_ambiguous_broker_error("insufficient buying power") is False

    fake = _FakeAlpacaBroker(
        bracket_result=(False, "Request timed out after 10s", {}),
        positions_seq=[[], [{"symbol": "AAPL", "qty": "5"}]],
        orders_seq=[[], []],
    )
    ok, msg, meta = AutoPortfolioManager._mirror_open_to_alpaca_with_meta(
        symbol="AAPL",
        side="BUY",
        spot_price=200.0,
        stop_loss_price=180.0,
        take_profit_price=240.0,
        cfg=AutoPilotConfig(use_alpaca_bracket_orders=True),
        quantity=5,
        broker=fake,
    )
    assert ok is True
    assert meta["broker_sync_status"] == "SYNCED"
    assert meta["reconciled_from_ambiguous"] is True
    # Only the single bracket call was sent; NO duplicate fallback market order!
    assert len(fake.submit_calls) == 1


def test_ambiguous_bracket_halts_fallback_if_reconciliation_fails() -> None:
    fake = _FakeAlpacaBroker(
        bracket_result=(False, "HTTP 502 Bad Gateway", {}),
        raise_on_recon=True,
    )
    ok, msg, meta = AutoPortfolioManager._mirror_open_to_alpaca_with_meta(
        symbol="MSFT",
        side="BUY",
        spot_price=400.0,
        stop_loss_price=360.0,
        take_profit_price=480.0,
        cfg=AutoPilotConfig(use_alpaca_bracket_orders=True),
        quantity=2,
        broker=fake,
    )
    assert ok is False
    assert meta["broker_sync_status"] == "OUTCOME_UNKNOWN"
    assert meta["outcome"] == "unknown"
    assert len(fake.submit_calls) == 1
