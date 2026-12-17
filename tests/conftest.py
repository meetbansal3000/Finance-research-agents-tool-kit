"""Shared pytest fixtures for test isolation."""

import pytest

import scripts.fast_risk_daemon as fast_risk_daemon_mod
import tools.alert_dispatcher as alert_mod
import tools.auto_portfolio_manager as apm_mod
import tools.ledger as ledger_mod


@pytest.fixture(autouse=True)
def isolate_ledger_hmac_key(tmp_path, monkeypatch):
    """Prevent tests from reading or mutating production secrets, alert logs, or daemon flags."""
    monkeypatch.setattr(ledger_mod, "KEY_FILE_PATH", str(tmp_path / ".provenance_key.sec"))
    monkeypatch.setattr(ledger_mod, "_SESSION_HMAC_KEY", None)

    alerts_dir = tmp_path / "alerts"
    alerts_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(alert_mod, "ALERTS_DIR", str(alerts_dir))
    monkeypatch.setattr(alert_mod, "DISPATCHED_WEBHOOKS_LOG", str(alerts_dir / "dispatched_webhooks.jsonl"))
    monkeypatch.setattr(alert_mod, "_DISPATCHER_INSTANCE", None)
    for var in (
        "DISCORD_WEBHOOK_URL",
        "SLACK_WEBHOOK_URL",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "GENERIC_WEBHOOK_URL",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setattr(apm_mod, "SIDECAR_LOG_PATH", str(tmp_path / "sidecar_mgmt_log.jsonl"))
    monkeypatch.setattr(fast_risk_daemon_mod, "STOP_FLAG_PATH", str(tmp_path / "fast_daemon.stop"))
    monkeypatch.setattr(fast_risk_daemon_mod, "PID_LOCK_PATH", str(tmp_path / "fast_daemon.pid.lock"))
