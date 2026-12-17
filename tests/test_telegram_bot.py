"""
tests/test_telegram_bot.py
Unit tests for tools/telegram_bot.py and fast_risk_daemon Telegram bot lifecycle.
"""

import io
import json
import sys
import urllib.error
from unittest.mock import MagicMock

import pytest

from scripts import fast_risk_daemon
from tools.alert_dispatcher import WebhookAlertDispatcher
from tools.auto_portfolio_manager import AutoPilotConfig
from tools.telegram_bot import TelegramCommandBot, chunk_telegram_message


class _DummyResponse:
    def __init__(self, payload: dict):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _make_bot(tmp_path, portfolio=None, daemon_status=None, state=None, alerts=None):
    pf_data = portfolio or {
        "currency": "USD",
        "currency_symbol": "$",
        "total_equity": 102500.0,
        "cash_balance": 50000.0,
        "buying_power": 50000.0,
        "total_unrealized_pnl": 2500.0,
        "total_realized_pnl": 1200.0,
        "gross_exposure": 52500.0,
        "net_exposure": 52500.0,
        "leverage_ratio": 0.51,
        "max_leverage": 1.0,
        "margin_used": 0.0,
        "open_orders": [],
        "open_orders_count": 0,
        "positions": [
            {
                "position_id": "POS_0001",
                "symbol": "NVDA",
                "asset_class": "Equities",
                "side": "BUY",
                "quantity": 100.0,
                "entry_price": 120.0,
                "current_price": 135.0,
                "market_value": 13500.0,
                "unrealized_pnl": 1500.0,
                "unrealized_pnl_pct": 12.5,
            }
        ],
    }
    status_path = tmp_path / "fast_daemon_status.json"
    status_path.write_text(
        json.dumps(
            daemon_status
            or {
                "running": True,
                "pid": 4321,
                "mode": "FAST_TICK",
                "ticks": 42,
                "last_latency_ms": 18.4,
                "last_tick_at": "2026-12-16T03:55:00+00:00",
                "market_open": False,
                "execution_enabled": False,
                "alpaca_stream_connected": True,
            }
        ),
        encoding="utf-8",
    )

    state_path = tmp_path / "auto_pilot_state.json"
    state_path.write_text(
        json.dumps(
            state
            or {
                "high_water_marks": {"POS_0001": 15.0},
                "daily_circuit_breakers": {"tripped": False, "triggers": []},
            }
        ),
        encoding="utf-8",
    )

    engine = MagicMock()
    engine.load_portfolio.return_value = pf_data

    mgr = MagicMock()
    mgr.state_path = str(state_path)
    mgr.get_config.return_value = AutoPilotConfig(enabled=True)

    dispatcher = MagicMock(spec=WebhookAlertDispatcher)
    dispatcher.load_recent_dispatches.return_value = (
        alerts
        if alerts is not None
        else [
            {
                "timestamp": "2026-12-16T03:50:00+00:00",
                "severity": "WARNING",
                "symbol": "NVDA",
                "event_type": "RISK_WARNING",
                "payload_summary": "NVDA pullback <threshold>",
            }
        ]
    )

    bot = TelegramCommandBot(
        token="123456:TEST_TOKEN",
        chat_id="8882646622",
        engine=engine,
        mgr=mgr,
        status_path=str(status_path),
        dispatcher=dispatcher,
        poll_timeout=0,
    )
    return bot


def test_unauthorized_chat_id_is_rejected(tmp_path):
    bot = _make_bot(tmp_path)
    assert bot.is_authorized("8882646622") is True
    assert bot.is_authorized("9999999999") is False
    assert bot.handle_command("9999999999", "/status") is None


def test_command_handlers_format_status_positions_risk_and_alerts(tmp_path, monkeypatch):
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    bot = _make_bot(tmp_path)

    help_msg = bot.handle_command("8882646622", "/help")
    assert "/status" in help_msg and "/positions" in help_msg

    status_msg = bot.handle_command("8882646622", "/status@Financetoolkitsummarybot")
    assert "RUNNING (PID 4321)" in status_msg
    assert "$102,500.00" in status_msg
    assert "Open Positions:</b> 1" in status_msg

    positions_msg = bot.handle_command("8882646622", "/positions")
    assert "NVDA" in positions_msg
    assert "POS_0001" in positions_msg

    no_arg_pos = bot.handle_command("8882646622", "/position")
    assert "Please specify a symbol" in no_arg_pos
    assert "NVDA" in no_arg_pos

    pos_detail = bot.handle_command("8882646622", "/position nvda")
    assert "Position: NVDA" in pos_detail
    assert "Peak P&amp;L (HWM):" in pos_detail
    assert "+15.00%" in pos_detail

    missing_pos = bot.handle_command("8882646622", "/position <script>")
    assert "&lt;script&gt;" in missing_pos

    risk_msg = bot.handle_command("8882646622", "/risk")
    assert "Leverage:</b> 0.51x" in risk_msg
    assert "Daily Circuit Breaker:</b> OK" in risk_msg

    alerts_msg = bot.handle_command("8882646622", "/alerts")
    assert "NVDA" in alerts_msg
    assert "&lt;threshold&gt;" in alerts_msg


def test_chunk_telegram_message_respects_max_length():
    long_text = "\n".join(f"line-{i:04d} " + ("x" * 80) for i in range(100))
    chunks = chunk_telegram_message(long_text, max_len=4096)
    assert len(chunks) >= 2
    assert all(len(c) <= 4096 for c in chunks)
    assert "\n".join(chunks) == long_text


def test_poll_once_processes_updates_and_advances_offset(tmp_path, monkeypatch):
    bot = _make_bot(tmp_path)
    sent_calls = []

    def fake_urlopen(req, timeout=0):
        url = req.full_url
        if "getUpdates" in url:
            return _DummyResponse(
                {
                    "ok": True,
                    "result": [
                        {
                            "update_id": 100,
                            "message": {"chat": {"id": 9999999}, "text": "/status"},
                        },
                        {
                            "update_id": 101,
                            "message": {"chat": {"id": 8882646622}, "text": "/positions"},
                        },
                    ],
                }
            )
        if "sendMessage" in url:
            sent_calls.append(json.loads(req.data.decode("utf-8")))
            return _DummyResponse({"ok": True, "result": {"message_id": 1}})
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    processed = bot.poll_once()
    assert processed == 2
    assert bot._offset == 102
    assert len(sent_calls) == 1
    assert sent_calls[0]["chat_id"] == "8882646622"
    assert "Open Positions" in sent_calls[0]["text"]


def test_poll_loop_handles_409_conflict_gracefully(tmp_path, monkeypatch):
    bot = _make_bot(tmp_path)

    def fake_poll_once():
        raise urllib.error.HTTPError(
            url="https://api.telegram.org/botx/getUpdates",
            code=409,
            msg="Conflict",
            hdrs=None,
            fp=io.BytesIO(b"Conflict"),
        )

    monkeypatch.setattr(bot, "poll_once", fake_poll_once)
    monkeypatch.setattr(bot._stop_event, "wait", lambda _s: (bot._stop_event.set() or True))

    bot._poll_loop()
    assert bot._consecutive_errors == 1


def test_fast_risk_daemon_starts_and_stops_telegram_bot(monkeypatch):
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_POLLING_ENABLED", "true")
    monkeypatch.setattr(sys, "argv", ["fast_risk_daemon.py", "--tick-seconds", "1"])

    fake_stream = MagicMock()
    fake_stream.is_configured = False
    monkeypatch.setattr(fast_risk_daemon, "get_alpaca_stream", lambda: fake_stream)
    monkeypatch.setattr(fast_risk_daemon, "PaperTradingEngine", lambda **_kw: MagicMock())

    fake_mgr = MagicMock()
    fake_mgr.get_config.return_value = MagicMock(fast_tick_seconds=1)
    monkeypatch.setattr(fast_risk_daemon, "AutoPortfolioManager", lambda **_kw: fake_mgr)
    monkeypatch.setattr(fast_risk_daemon, "save_fast_daemon_status", lambda *_a, **_kw: None)
    monkeypatch.setattr(fast_risk_daemon.time, "sleep", lambda _s: None)

    fake_bot = MagicMock()
    monkeypatch.setattr(fast_risk_daemon, "TelegramCommandBot", lambda **_kw: fake_bot)

    def _one_tick_and_stop(**_kw):
        with open(fast_risk_daemon.STOP_FLAG_PATH, "w", encoding="utf-8") as f:
            f.write("stop")
        return {"last_slow_ts": 1.0, "ticks": 1, "status": {}, "result": {}}

    monkeypatch.setattr(fast_risk_daemon, "run_daemon_iteration", _one_tick_and_stop)

    try:
        fast_risk_daemon.main()
    finally:
        if fast_risk_daemon.os.path.exists(fast_risk_daemon.STOP_FLAG_PATH):
            fast_risk_daemon.os.remove(fast_risk_daemon.STOP_FLAG_PATH)

    assert fake_bot.start.call_count == 1
    assert fake_bot.stop.call_count == 1
