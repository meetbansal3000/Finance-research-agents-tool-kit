"""Tests for per-user encrypted BYOK API key vault and multi-user isolation."""

from __future__ import annotations

from fastapi.testclient import TestClient

from terminal.cache import SQLiteTTLCache
from terminal.server import create_app
from tools import auth_gate, user_key_vault


def test_encrypt_decrypt_roundtrip_and_cross_user_isolation():
    secret = "master-secret-for-vault-test"
    keys = {"NVIDIA_API_KEY": "nvapi-alice-1234", "GEMINI_API_KEY": "gem-alice-5678", "UNALLOWED_KEY": "ignored"}

    blob = user_key_vault.encrypt_user_keys("alice", keys, secret=secret)
    assert blob.startswith("v1$")
    assert "nvapi-alice-1234" not in blob

    # Alice can decrypt her own keys; unallowed keys were stripped
    restored = user_key_vault.decrypt_user_keys("alice", blob, secret=secret)
    assert restored == {"NVIDIA_API_KEY": "nvapi-alice-1234", "GEMINI_API_KEY": "gem-alice-5678"}

    # Bob CANNOT decrypt Alice's blob even with the same server master secret
    assert user_key_vault.decrypt_user_keys("bob", blob, secret=secret) == {}

    # Tampered ciphertext fails MAC verification
    tampered = blob[:-4] + ("AAAA" if blob[-4:] != "AAAA" else "BBBB")
    assert user_key_vault.decrypt_user_keys("alice", tampered, secret=secret) == {}


def test_save_load_clear_local_vault_isolated_per_user(monkeypatch, tmp_path):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)
    monkeypatch.setenv("MERIDIAN_AUTH_SECRET", "vault-secret-123")

    ok, _ = user_key_vault.save_user_keys("alice", {"FINNHUB_API_KEY": "fh-alice"}, vault_dir=tmp_path)
    assert ok is True
    ok, _ = user_key_vault.save_user_keys("bob", {"FINNHUB_API_KEY": "fh-bob"}, vault_dir=tmp_path)
    assert ok is True

    assert user_key_vault.load_user_keys("alice", vault_dir=tmp_path) == {"FINNHUB_API_KEY": "fh-alice"}
    assert user_key_vault.load_user_keys("bob", vault_dir=tmp_path) == {"FINNHUB_API_KEY": "fh-bob"}

    user_key_vault.clear_user_keys("alice", vault_dir=tmp_path)
    assert user_key_vault.load_user_keys("alice", vault_dir=tmp_path) == {}
    assert user_key_vault.load_user_keys("bob", vault_dir=tmp_path) == {"FINNHUB_API_KEY": "fh-bob"}


def test_health_redacts_db_path_when_auth_enabled(monkeypatch, tmp_path):
    hashed = auth_gate.hash_password("pw")
    monkeypatch.setenv("MERIDIAN_AUTH_ENABLED", "true")
    monkeypatch.setenv("MERIDIAN_AUTH_USERS", f"friend:{hashed}")
    monkeypatch.setenv("MERIDIAN_AUTH_SECRET", "health-secret")

    cache = SQLiteTTLCache(db_path=tmp_path / "cache.db")
    app = create_app(cache=cache)
    with TestClient(app) as client:
        resp = client.get("/api/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert "db_path" not in (body.get("cache") or {})


def test_storage_get_tenant_id_scopes_to_authenticated_user(monkeypatch):
    import data.storage as storage_mod

    monkeypatch.delenv("TENANT_ID", raising=False)
    monkeypatch.delenv("MERIDIAN_AUTH_ENABLED", raising=False)
    assert storage_mod.get_tenant_id() == "default"

    class _FakeSt:
        session_state = {"meridian_auth_user": "Alice"}

    monkeypatch.setattr(storage_mod, "HAS_STREAMLIT", True)
    monkeypatch.setattr(storage_mod, "st", _FakeSt, raising=False)
    monkeypatch.setenv("MERIDIAN_AUTH_ENABLED", "true")
    assert storage_mod.get_tenant_id() == "alice"
    assert storage_mod.get_tenant_id("explicit_tenant") == "explicit_tenant"


def test_user_guide_pdf_served_on_login_page(monkeypatch, tmp_path):
    hashed = auth_gate.hash_password("pw")
    monkeypatch.setenv("MERIDIAN_AUTH_ENABLED", "true")
    monkeypatch.setenv("MERIDIAN_AUTH_USERS", f"friend:{hashed}")
    monkeypatch.setenv("MERIDIAN_AUTH_SECRET", "pdf-secret")

    cache = SQLiteTTLCache(db_path=tmp_path / "cache.db")
    app = create_app(cache=cache)
    with TestClient(app) as client:
        login = client.get("/login")
        assert login.status_code == 200
        assert "/user-guide.pdf" in login.text

        pdf_resp = client.get("/user-guide.pdf")
        assert pdf_resp.status_code == 200
        assert pdf_resp.headers["content-type"].startswith("application/pdf")
        assert pdf_resp.content.startswith(b"%PDF")
