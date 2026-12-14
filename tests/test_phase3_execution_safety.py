"""
tests/test_phase3_execution_safety.py
Deterministic offline unit tests for Phase 3 execution safety, kill switch,
dual-flag live guard, order idempotency, fail-closed risk gates, and daemon/sentry hardening.
"""

from __future__ import annotations

import datetime
import json
import logging
import sys
from unittest.mock import MagicMock

import numpy as np
import pytest

from data.storage import SQLiteStorage, StorageWriteError
from scripts import fast_risk_daemon
from tools.alpaca_committee_investor import AlpacaCommitteeInvestor
from tools.broker_client import (
    AlpacaBrokerClient,
    MultiExchangeRouter,
    TradingKillSwitchError,
    generate_client_order_id,
    is_kill_switch_active,
    validate_trading_mode_guard,
)
from tools.journal_gate import JournalGate
from tools.risk_sentry import MAX_ALERT_LOG_BYTES, PortfolioRiskSentry


# =============================================================================
# 1. GLOBAL KILL SWITCH TESTS
# =============================================================================


@pytest.mark.parametrize("env_val", ["1", "true", "TRUE", "yes", "on"])
def test_kill_switch_env_var_blocks_orders_and_committee(monkeypatch, env_val):
    monkeypatch.setenv("TRADING_KILL_SWITCH", env_val)

    active, reason = is_kill_switch_active(sentinel_paths=[])
    assert active is True
    assert "TRADING_KILL_SWITCH" in reason

    client = AlpacaBrokerClient(is_paper=True, api_key="", secret_key="")
    with pytest.raises(TradingKillSwitchError):
        client.submit_order(symbol="AAPL", quantity=10, side="buy", price=200.0)

    router = MultiExchangeRouter(active_mode="SIMULATION_PAPER")
    with pytest.raises(TradingKillSwitchError):
        router.route_and_execute(
            symbol="AAPL",
            asset_class="Equities",
            side="BUY",
            quantity=10,
            price=200.0,
        )

    mock_broker = MagicMock(spec=AlpacaBrokerClient)
    mock_broker.is_paper = True
    mock_broker.base_url = AlpacaBrokerClient.PAPER_URL
    investor = AlpacaCommitteeInvestor(broker_client=mock_broker)
    report = investor.run_committee_rebalance(candidate_tickers=["AAPL"], dry_run=False)
    assert report.status == "BLOCKED_BY_KILL_SWITCH"
    assert "TRADING_KILL_SWITCH" in (report.error or "")
    assert mock_broker.submit_order.call_count == 0


def test_kill_switch_sentinel_file_blocks_submit_order(monkeypatch, tmp_path):
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    monkeypatch.chdir(tmp_path)
    alerts_dir = tmp_path / "alerts"
    alerts_dir.mkdir(parents=True, exist_ok=True)
    sentinel = alerts_dir / "KILL_SWITCH"
    sentinel.write_text("MANUAL HALT\n", encoding="utf-8")

    active, reason = is_kill_switch_active()
    assert active is True
    assert "KILL_SWITCH" in reason

    client = AlpacaBrokerClient(is_paper=True, api_key="", secret_key="")
    with pytest.raises(TradingKillSwitchError):
        client.submit_order(symbol="MSFT", quantity=5, side="buy", price=400.0)


# =============================================================================
# 2. DUAL-FLAG LIVE OPT-IN GUARD TESTS
# =============================================================================


def test_dual_flag_live_guard_blocks_unless_all_three_flags_set(monkeypatch):
    monkeypatch.delenv("TRADING_MODE", raising=False)
    monkeypatch.delenv("LIVE_TRADING_ENABLED", raising=False)

    # Default paper mode succeeds
    validate_trading_mode_guard(
        is_paper=True,
        base_url=AlpacaBrokerClient.PAPER_URL,
        allow_live=False,
    )

    # Missing all env flags -> blocked
    with pytest.raises(ValueError, match="Live trading is strictly prohibited"):
        validate_trading_mode_guard(
            is_paper=False,
            base_url=AlpacaBrokerClient.LIVE_URL,
            allow_live=True,
        )

    # Missing LIVE_TRADING_ENABLED -> blocked
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "false")
    with pytest.raises(ValueError, match="Live trading is strictly prohibited"):
        AlpacaBrokerClient(
            is_paper=False,
            base_url=AlpacaBrokerClient.LIVE_URL,
            allow_live=True,
        )

    # Missing allow_live=True -> blocked
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "true")
    with pytest.raises(ValueError, match="Live trading is strictly prohibited"):
        AlpacaBrokerClient(
            is_paper=False,
            base_url=AlpacaBrokerClient.LIVE_URL,
            allow_live=False,
        )

    # All three explicitly enabled -> permitted
    live_client = AlpacaBrokerClient(
        is_paper=False,
        base_url=AlpacaBrokerClient.LIVE_URL,
        allow_live=True,
        api_key="",
        secret_key="",
    )
    assert live_client.is_paper is False
    assert live_client.base_url == AlpacaBrokerClient.LIVE_URL


# =============================================================================
# 3. DETERMINISTIC IDEMPOTENCY & TRADE_LEDGER PERSISTENCE TESTS
# =============================================================================


def test_generate_client_order_id_deterministic_and_bounded():
    cid1 = generate_client_order_id(
        tenant_id="tenant_a",
        mode="paper",
        strategy_name="Committee",
        ticker="nvda",
        side="buy",
        qty=15,
        run_id="run-123",
    )
    cid2 = generate_client_order_id(
        tenant_id="tenant_a",
        mode="paper",
        strategy_name="Committee",
        ticker="NVDA",
        side="BUY",
        qty=15.0,
        run_id="run-123",
    )
    cid3 = generate_client_order_id(
        tenant_id="tenant_a",
        mode="paper",
        strategy_name="Committee",
        ticker="NVDA",
        side="BUY",
        qty=16.0,
        run_id="run-123",
    )

    assert cid1 == cid2
    assert cid1 != cid3
    assert cid1.startswith("fg-")
    assert len(cid1) <= 48


def test_submit_order_persists_to_trade_ledger_and_includes_client_order_id(monkeypatch, tmp_path):
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)

    storage = SQLiteStorage(db_path=tmp_path / "test_trades.db", tenant_id="t_phase3")
    monkeypatch.setattr("tools.broker_client.get_storage", lambda: storage)
    monkeypatch.setattr("tools.broker_client.get_tenant_id", lambda: "t_phase3")

    client = AlpacaBrokerClient(is_paper=True, api_key="", secret_key="")
    ok, _msg, rec = client.submit_order(
        symbol="AAPL",
        quantity=10,
        side="buy",
        price=210.0,
        strategy_name="UnitTestStrat",
        rationale="Deterministic idempotency test",
    )
    assert ok is True
    assert rec["order_id"].startswith("sim-")
    assert rec["client_order_id"].startswith("fg-")
    assert len(rec["client_order_id"]) <= 48
    assert rec["ledger_persisted"] is True

    trades = storage.fetch_trades(mode="paper", ticker="AAPL")
    assert len(trades) == 1
    assert trades[0]["client_order_id"] == rec["client_order_id"]
    assert trades[0]["strategy_name"] == "UnitTestStrat"
    assert trades[0]["rationale"] == "Deterministic idempotency test"


def test_submit_order_sends_client_order_id_in_alpaca_payload(monkeypatch, tmp_path):
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    storage = SQLiteStorage(db_path=tmp_path / "test_api_trades.db", tenant_id="t_api")
    monkeypatch.setattr("tools.broker_client.get_storage", lambda: storage)
    monkeypatch.setattr("tools.broker_client.get_tenant_id", lambda: "t_api")

    captured_payloads = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"id": "alp-ord-999", "status": "accepted"}).encode("utf-8")

    def _fake_urlopen(req, timeout=12):
        captured_payloads.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)

    client = AlpacaBrokerClient(is_paper=True, api_key="PKTEST123456", secret_key="SKTEST123456")
    ok, _msg, rec = client.submit_order(
        symbol="NVDA",
        quantity=5,
        side="buy",
        price=130.0,
        client_order_id="fg-custom-order-001",
    )
    assert ok is True
    assert len(captured_payloads) == 1
    assert captured_payloads[0]["client_order_id"] == "fg-custom-order-001"
    assert rec["client_order_id"] == "fg-custom-order-001"
    assert rec["ledger_persisted"] is True


def test_submit_order_handles_storage_write_error_without_silent_swallow(monkeypatch, caplog):
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)

    class _FailingStorage:
        def record_trade(self, _trade):
            raise StorageWriteError("disk full")

    monkeypatch.setattr("tools.broker_client.get_storage", lambda: _FailingStorage())

    client = AlpacaBrokerClient(is_paper=True, api_key="", secret_key="")
    with caplog.at_level(logging.ERROR):
        ok, _msg, rec = client.submit_order(
            symbol="TSLA",
            quantity=2,
            side="buy",
            price=250.0,
            strict_ledger=False,
        )
    assert ok is True
    assert rec["ledger_persisted"] is False
    assert "disk full" in rec["ledger_warning"]
    assert "Failed to persist trade" in caplog.text

    with pytest.raises(StorageWriteError, match="disk full"):
        client.submit_order(
            symbol="TSLA",
            quantity=2,
            side="buy",
            price=250.0,
            strict_ledger=True,
        )


# =============================================================================
# 4. FAIL-CLOSED RISK GATES TESTS
# =============================================================================


@pytest.mark.parametrize("bad_equity", [0.0, -5000.0, None, float("nan"), float("inf")])
def test_journal_gate_fails_closed_on_invalid_or_non_positive_equity(bad_equity):
    future_date = (datetime.date.today() + datetime.timedelta(days=14)).isoformat()
    passed, msg, details = JournalGate.validate_trade(
        thesis="Strong secular AI memory cycle",
        invalidation_condition="Gross margin drops below 35%",
        order_cost=1000.0,
        total_equity=bad_equity,  # type: ignore[arg-type]
        review_date=future_date,
    )
    assert passed is False
    assert "Invalid or non-positive total_equity; blocking trade fail-closed" in msg
    assert details["reason"] == "INVALID_OR_NON_POSITIVE_TOTAL_EQUITY"


def test_journal_gate_append_logs_and_optionally_raises(monkeypatch, tmp_path, caplog):
    bad_path = str(tmp_path / "journal.csv")

    def _fail_open(*_args, **_kwargs):
        raise OSError("permission denied")

    monkeypatch.setattr("builtins.open", _fail_open)
    with caplog.at_level(logging.ERROR):
        res = JournalGate.append_journal_record(
            order_id="ord-1",
            symbol="AAPL",
            side="BUY",
            entry_price=200.0,
            quantity=10.0,
            thesis="Test thesis",
            invalidation_condition="Stop at 180",
            review_date="2027-01-01",
            journal_csv_path=bad_path,
            raise_on_error=False,
        )
    assert res is False
    assert "Failed to append journal record" in caplog.text

    with pytest.raises(OSError, match="permission denied"):
        JournalGate.append_journal_record(
            order_id="ord-1",
            symbol="AAPL",
            side="BUY",
            entry_price=200.0,
            quantity=10.0,
            thesis="Test thesis",
            invalidation_condition="Stop at 180",
            review_date="2027-01-01",
            journal_csv_path=bad_path,
            raise_on_error=True,
        )


def test_committee_fails_closed_when_day_trader_bridge_unavailable_in_live_run(monkeypatch):
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    mock_broker = MagicMock(spec=AlpacaBrokerClient)
    mock_broker.is_paper = True
    mock_broker.base_url = AlpacaBrokerClient.PAPER_URL
    mock_broker.is_configured = False
    mock_broker.get_orders.return_value = []
    mock_broker.get_account.return_value = {"status": "SIMULATED_ACTIVE"}

    investor = AlpacaCommitteeInvestor(
        budget_usd=100_000.0,
        min_margin_of_safety_pct=-200.0,
        reject_stretched_skeptic=False,
        enforce_day_trader_skill=True,
        broker_client=mock_broker,
    )
    monkeypatch.setattr(investor.day_trader_bridge, "is_available", lambda: False)

    report = investor.run_committee_rebalance(
        candidate_tickers=["MU"],
        dossier_overrides={"MU": {"audit_status": "PASS", "spot_price": 100.0, "dcf_fair_value": 150.0, "skeptic_verdict": "ROBUST"}},
        screener_rows={"MU": {"status": "OK", "conviction_score": 85, "stance": "High-Conviction Buy"}},
        cov_matrix=np.array([[0.04]], dtype=float),
        expected_returns_map={"MU": 0.25},
        dry_run=False,
    )
    assert "MU" in report.rejected_tickers
    assert "day_trader_bridge unavailable" in report.rejected_tickers["MU"]
    assert len(report.order_plans) == 0
    assert mock_broker.submit_order.call_count == 0


# =============================================================================
# 5. DAEMON & RISK SENTRY RELIABILITY TESTS
# =============================================================================


def test_fast_risk_daemon_survives_single_transient_iteration_error(monkeypatch):
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    monkeypatch.setattr(sys, "argv", ["fast_risk_daemon.py", "--tick-seconds", "1"])

    fake_stream = MagicMock()
    fake_stream.is_configured = False
    monkeypatch.setattr(fast_risk_daemon, "get_alpaca_stream", lambda: fake_stream)
    monkeypatch.setattr(fast_risk_daemon, "PaperTradingEngine", lambda **_kw: MagicMock())

    fake_mgr = MagicMock()
    fake_cfg = MagicMock(fast_tick_seconds=1)
    fake_mgr.get_config.return_value = fake_cfg
    monkeypatch.setattr(fast_risk_daemon, "AutoPortfolioManager", lambda **_kw: fake_mgr)

    saved_statuses = []
    monkeypatch.setattr(
        fast_risk_daemon,
        "save_fast_daemon_status",
        lambda st, **_kw: saved_statuses.append(st),
    )
    monkeypatch.setattr(fast_risk_daemon.time, "sleep", lambda _s: None)

    calls = {"n": 0}

    def _flaky_iteration(**_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient network timeout")
        # Succeed on second tick, then trigger stop flag to exit cleanly
        with open(fast_risk_daemon.STOP_FLAG_PATH, "w", encoding="utf-8") as f:
            f.write("stop")
        return {"last_slow_ts": 1.0, "ticks": 1, "status": {}, "result": {}}

    monkeypatch.setattr(fast_risk_daemon, "run_daemon_iteration", _flaky_iteration)

    try:
        fast_risk_daemon.main()
    finally:
        if fast_risk_daemon.os.path.exists(fast_risk_daemon.STOP_FLAG_PATH):
            fast_risk_daemon.os.remove(fast_risk_daemon.STOP_FLAG_PATH)

    assert calls["n"] == 2
    assert fake_stream.stop.call_count == 1
    assert saved_statuses[-1]["running"] is False
    assert saved_statuses[-1]["ticks"] == 1


def test_risk_sentry_rotates_large_alert_log(monkeypatch, tmp_path):
    sentry = PortfolioRiskSentry(alerts_dir=str(tmp_path))
    log_path = tmp_path / "risk_alerts.jsonl"
    # Pre-populate log file above MAX_ALERT_LOG_BYTES
    with open(log_path, "wb") as f:
        f.write(b"x" * (MAX_ALERT_LOG_BYTES + 64))

    monkeypatch.setattr("tools.risk_sentry.get_alert_dispatcher", lambda: MagicMock())

    audit = {
        "timestamp": "2026-12-14T00:00:00+00:00",
        "overall_status": "CRITICAL_RISK_BREACH",
        "status_badge": "CRITICAL",
        "total_breaches_count": 1,
        "total_warnings_count": 0,
        "portfolio_metrics": {
            "total_equity_usd": 100_000.0,
            "margin_utilization_pct": 10.0,
            "open_positions_count": 1,
        },
        "econometric_risk_metrics": {
            "var_95_cf_pct": 7.5,
            "var_95_cf_usd": 7500.0,
        },
        "breaches": [{"type": "PORTFOLIO_VAR_BREACH", "severity": "CRITICAL", "message": "VaR breach"}],
        "warnings": [],
    }
    sentry._record_alerts_and_state(audit)

    rotated = tmp_path / "risk_alerts.jsonl.1"
    assert rotated.exists()
    assert rotated.stat().st_size >= MAX_ALERT_LOG_BYTES
    assert log_path.exists()
    assert log_path.stat().st_size < 1024
