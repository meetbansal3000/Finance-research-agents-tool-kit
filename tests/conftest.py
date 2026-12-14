"""Shared pytest fixtures for test isolation."""

import pytest

import tools.ledger as ledger_mod


@pytest.fixture(autouse=True)
def isolate_ledger_hmac_key(tmp_path, monkeypatch):
    """Prevent tests from reading or mutating the repo-root .provenance_key.sec."""
    monkeypatch.setattr(ledger_mod, "KEY_FILE_PATH", str(tmp_path / ".provenance_key.sec"))
    monkeypatch.setattr(ledger_mod, "_SESSION_HMAC_KEY", None)
