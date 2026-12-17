"""Regression tests for portfolio preservation (never auto-reset) and Telegram issue alerts."""

from __future__ import annotations

import datetime
import json
from zoneinfo import ZoneInfo

import pytest

import tools.alert_dispatcher as alert_mod
from tools.alert_dispatcher import WebhookAlertDispatcher
from tools.auto_portfolio_manager import AutoPilotConfig, AutoPortfolioManager
from tools.paper_trading import PaperTradingEngine


def test_load_portfolio_never_auto_resets_on_corruption(tmp_path, monkeypatch):
    pf_path = tmp_path / "paper_portfolio.json"
    pe = PaperTradingEngine(portfolio_file=str(pf_path), initial_capital=1_000_000.0, enforce_journal_gate=False)
    ok, _, _ = pe.execute_trade("NVDA", "Equities", "BUY", quantity=10.0, price=150.0, queue_if_closed=False)
    assert ok is True

    # Corrupt the portfolio file on disk
    corrupt_bytes = '{"positions": [{"symbol": "NVDA"'
    pf_path.write_text(corrupt_bytes, encoding="utf-8")

    dispatched = []

    class _FakeDispatcher:
        def dispatch_risk_alert(self, **kwargs):
            dispatched.append(kwargs)
            return {"status": "DISPATCHED"}

    monkeypatch.setattr(alert_mod, "get_alert_dispatcher", lambda: _FakeDispatcher())

    with pytest.raises(RuntimeError, match="Automatic reset is disabled"):
        pe.load_portfolio()

    # Original file on disk must remain untouched (no silent $1M reset)
    assert pf_path.read_text(encoding="utf-8") == corrupt_bytes
    backups = list(tmp_path.glob("paper_portfolio.json.corrupt.*.bak"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == corrupt_bytes
    assert len(dispatched) == 1
    assert dispatched[0]["alert_type"] == "PORTFOLIO_LOAD_ERROR"
    assert dispatched[0]["severity"] == "CRITICAL"


def test_explicit_reset_creates_backup_snapshot(tmp_path):
    pf_path = tmp_path / "paper_portfolio.json"
    pe = PaperTradingEngine(portfolio_file=str(pf_path), initial_capital=500_000.0, enforce_journal_gate=False)
    pe.execute_trade("AAPL", "Equities", "BUY", quantity=5.0, price=200.0, queue_if_closed=False)
    before_raw = pf_path.read_text(encoding="utf-8")

    reset_state = pe.reset_portfolio(initial_cash=1_000_000.0)
    assert reset_state["positions"] == []
    assert reset_state["cash_balance"] == 1_000_000.0

    backups = list(tmp_path.glob("paper_portfolio.json.pre_reset.*.bak"))
    assert len(backups) == 1
    assert json.loads(backups[0].read_text(encoding="utf-8"))["positions"][0]["symbol"] == "AAPL"
    assert json.loads(before_raw)["positions"][0]["symbol"] == "AAPL"


def test_telegram_message_escapes_html_characters():
    disp = WebhookAlertDispatcher(telegram_token="tok", telegram_chat_id="123")
    html_msg = disp._build_telegram_message({
        "severity": "CRITICAL",
        "symbol": "NVDA<1>",
        "event_type": "BUG_ALERT",
        "message": "Error <ValueError>: price <= 0 & broken",
        "provenance_ledger_id": "LEDGER_0001",
    })
    assert "&lt;ValueError&gt;" in html_msg
    assert "price &lt;= 0 &amp; broken" in html_msg
    assert "NVDA&lt;1&gt;" in html_msg


def test_fast_tick_excludes_buggy_position_preserves_portfolio_and_pings_telegram(tmp_path, monkeypatch):
    pf_path = tmp_path / "pf.json"
    pe = PaperTradingEngine(portfolio_file=str(pf_path), initial_capital=1_000_000.0, enforce_journal_gate=False)
    ok1, _, _ = pe.execute_trade("NVDA", "Equities", "BUY", quantity=10.0, price=150.0, queue_if_closed=False)
    ok2, _, _ = pe.execute_trade("MSFT", "Equities", "BUY", quantity=5.0, price=400.0, queue_if_closed=False)
    assert ok1 and ok2

    alerts = []

    class _FakeDispatcher:
        def dispatch_risk_alert(self, **kwargs):
            alerts.append(kwargs)
            return {"status": "DISPATCHED"}

    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "cfg.json"),
        state_path=str(tmp_path / "state.json"),
        log_path=str(tmp_path / "log.jsonl"),
        alert_dispatcher=_FakeDispatcher(),
    )
    mgr.update_config(AutoPilotConfig(enabled=True, allow_after_hours_paper=True, auto_deploy_cash=False))

    import tools.auto_portfolio_manager as apm_mod
    orig_eval = apm_mod.evaluate_position_risk_and_chart

    def _boom_on_nvda(pos, sig, cfg, hwm):
        if pos.get("symbol") == "NVDA":
            raise ValueError("synthetic <bug> in NVDA evaluator")
        return orig_eval(pos, sig, cfg, hwm)

    monkeypatch.setattr(apm_mod, "evaluate_position_risk_and_chart", _boom_on_nvda)

    now_et = datetime.datetime(2026, 12, 16, 10, 0, tzinfo=ZoneInfo("America/New_York"))
    res = mgr.run_fast_tick(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"NVDA": 152.0, "MSFT": 405.0},
        now_et_override=now_et,
    )

    assert res["open_positions"] == 2
    assert any(a.get("action") == "ERROR_EXCLUDED" and a.get("symbol") == "NVDA" for a in res["actions_taken"])
    assert len(alerts) == 1
    assert alerts[0]["symbol"] == "NVDA"
    assert alerts[0]["alert_type"] == "POSITION_EVAL_EXCLUDED"


def test_antigravity_autofix_conversation_service_and_cooldown(tmp_path, monkeypatch):
    import tools.antigravity_autofix as agy_mod

    agy_mod._LAST_DISPATCH_TIMES.clear()
    queue_file = tmp_path / "issue_queue.jsonl"
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:59999")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "test-csrf")
    monkeypatch.setenv("ANTIGRAVITY_PROJECT_ID", "proj-1")

    calls = []

    class _FakeResp:
        def __init__(self):
            self._body = json.dumps({"conversation": {"id": "conv-abc-123"}}).encode("utf-8")

        def getcode(self):
            return 200

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, timeout=15):
        calls.append((req.full_url, json.loads(req.data.decode("utf-8"))))
        return _FakeResp()

    tg_alerts = []
    monkeypatch.setattr(agy_mod.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr(
        alert_mod,
        "dispatch_system_issue_alert",
        lambda **kw: tg_alerts.append(kw) or {"status": "DISPATCHED"},
    )

    r1 = agy_mod.dispatch_issue_to_antigravity(
        alert_type="POSITION_EVAL_EXCLUDED",
        step_name="fast-tick",
        message="ValueError: bad tick",
        symbol="NVDA",
        traceback_text="Traceback...",
        queue_path=str(queue_file),
        cooldown_seconds=1800.0,
        force=False,
        # Override pytest skip via env flag
    )
    # In pytest, ENABLE_ANTIGRAVITY_AUTOFIX unset skips unless enabled
    assert r1["status"] == "SKIPPED_PYTEST"

    monkeypatch.setenv("ENABLE_ANTIGRAVITY_AUTOFIX", "1")
    r2 = agy_mod.dispatch_issue_to_antigravity(
        alert_type="POSITION_EVAL_EXCLUDED",
        step_name="fast-tick",
        message="ValueError: bad tick",
        symbol="NVDA",
        traceback_text="Traceback...",
        queue_path=str(queue_file),
        cooldown_seconds=1800.0,
    )
    assert r2["status"] == "DISPATCHED_CONVERSATION_SERVICE"
    assert r2["conversation_id"] == "conv-abc-123"
    assert len(calls) == 1
    assert calls[0][0].endswith("/product.v1.ConversationService/CreateConversation")
    assert calls[0][1]["projectId"] == "proj-1"
    assert "NEVER reset" in calls[0][1]["prompt"][0]["text"]
    assert len(tg_alerts) == 1
    assert tg_alerts[0]["alert_type"] == "ANTIGRAVITY_FIX_DISPATCHED"

    # Immediate repeat for same key must be throttled
    r3 = agy_mod.dispatch_issue_to_antigravity(
        alert_type="POSITION_EVAL_EXCLUDED",
        step_name="fast-tick",
        message="ValueError: bad tick",
        symbol="NVDA",
        queue_path=str(queue_file),
        cooldown_seconds=1800.0,
    )
    assert r3["status"] == "THROTTLED"
    assert len(calls) == 1


def test_antigravity_autofix_falls_back_to_cli_and_queue(tmp_path, monkeypatch):
    import tools.antigravity_autofix as agy_mod

    agy_mod._LAST_DISPATCH_TIMES.clear()
    queue_file = tmp_path / "issue_queue.jsonl"
    monkeypatch.setenv("ENABLE_ANTIGRAVITY_AUTOFIX", "1")
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)

    spawned = []
    monkeypatch.setattr(agy_mod, "_resolve_agy_exe", lambda: "agy.exe")
    monkeypatch.setattr(agy_mod, "_spawn_agy_cli_worker", lambda **kw: spawned.append(kw) or True)

    r1 = agy_mod.dispatch_issue_to_antigravity(
        alert_type="DAEMON_ITERATION_ERROR",
        step_name="daemon",
        message="RuntimeError: boom",
        symbol="DAEMON",
        queue_path=str(queue_file),
    )
    assert r1["status"] == "DISPATCHED_AGY_CLI"
    assert len(spawned) == 1

    # When neither LS nor CLI is available, durability queue still records the issue
    monkeypatch.setattr(agy_mod, "_resolve_agy_exe", lambda: None)
    r2 = agy_mod.dispatch_issue_to_antigravity(
        alert_type="OTHER_ERROR",
        step_name="other",
        message="KeyError: foo",
        symbol="AAPL",
        queue_path=str(queue_file),
    )
    assert r2["status"] == "QUEUED_MANUAL"
    lines = [json.loads(line) for line in queue_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 2
