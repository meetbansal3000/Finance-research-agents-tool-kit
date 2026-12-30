"""Unit and integration tests for shared User ID + Password auth gate (tools/auth_gate.py + terminal/server.py)."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from terminal.cache import SQLiteTTLCache
from terminal.server import create_app
from tools import auth_gate


@pytest.fixture(autouse=True)
def _clean_auth_env(monkeypatch):
    monkeypatch.delenv("MERIDIAN_AUTH_ENABLED", raising=False)
    monkeypatch.delenv("MERIDIAN_AUTH_USERS", raising=False)
    monkeypatch.delenv("MERIDIAN_AUTH_SECRET", raising=False)
    monkeypatch.delenv("MERIDIAN_TERMINAL_API_TOKEN", raising=False)
    auth_gate.reset_rate_limiter()
    yield
    auth_gate.reset_rate_limiter()


def test_password_hash_and_verify_roundtrip():
    hashed = auth_gate.hash_password("S3cur3-P@ss!")
    assert hashed.startswith("scrypt$")
    assert auth_gate.verify_password("S3cur3-P@ss!", hashed) is True
    assert auth_gate.verify_password("wrong-pass", hashed) is False
    assert auth_gate.verify_password("", hashed) is False
    assert auth_gate.verify_password("S3cur3-P@ss!", "invalid-format") is False


def test_parse_users_and_rate_limiter(monkeypatch):
    h1 = auth_gate.hash_password("pass1")
    h2 = auth_gate.hash_password("pass2")
    monkeypatch.setenv("MERIDIAN_AUTH_USERS", f"alice:{h1},bob:{h2}")

    users = auth_gate.parse_auth_users()
    assert set(users.keys()) == {"alice", "bob"}

    ok, err = auth_gate.authenticate_user("alice", "pass1", client_key="1.2.3.4")
    assert ok is True
    assert err == ""

    # 5 failed attempts trigger lockout
    for _ in range(5):
        ok, _ = auth_gate.authenticate_user("alice", "bad", client_key="1.2.3.4")
        assert ok is False

    ok, err = auth_gate.authenticate_user("alice", "pass1", client_key="1.2.3.4")
    assert ok is False
    assert "Too many failed attempts" in err


def test_session_and_handoff_tokens(monkeypatch):
    monkeypatch.setenv("MERIDIAN_AUTH_SECRET", "unit-test-shared-secret")

    sess_tok = auth_gate.create_session_token("friend", ttl_seconds=120, purpose="session")
    assert auth_gate.verify_session_token(sess_tok, expected_purpose="session") == "friend"
    assert auth_gate.verify_session_token(sess_tok, expected_purpose="handoff") is None
    assert auth_gate.verify_session_token(sess_tok + "tamper", expected_purpose="session") is None

    handoff_url = auth_gate.build_handoff_url("https://demo.ts.net:8443", "friend", ttl_seconds=120)
    assert "auth_handoff=" in handoff_url
    token_val = handoff_url.split("auth_handoff=", 1)[1]
    assert auth_gate.verify_session_token(token_val, expected_purpose="handoff") == "friend"


def test_terminal_auth_gate_protects_routes_and_supports_login_and_handoff(monkeypatch, tmp_path):
    hashed = auth_gate.hash_password("friend-secret")
    monkeypatch.setenv("MERIDIAN_AUTH_ENABLED", "true")
    monkeypatch.setenv("MERIDIAN_AUTH_USERS", f"friend:{hashed}")
    monkeypatch.setenv("MERIDIAN_AUTH_SECRET", "shared-secret-xyz")

    app = create_app(cache=SQLiteTTLCache(str(tmp_path / "auth_test_cache.db")))
    with TestClient(app) as client:
        # Healthcheck stays reachable for Docker / Streamlit health probe
        health = client.get("/api/health")
        assert health.status_code == 200

        # Unauthenticated API call -> 401
        r_api = client.get("/api/desk/state")
        assert r_api.status_code == 401

        # Unauthenticated root -> redirect to /login
        r_root = client.get("/", follow_redirects=False)
        assert r_root.status_code == 303
        assert r_root.headers["location"] == "/login"

        # Invalid login -> 401
        r_bad = client.post("/login", data={"username": "friend", "password": "wrong"})
        assert r_bad.status_code == 401

        # Valid login -> sets HttpOnly cookie and unlocks /api/desk/state
        r_ok = client.post(
            "/login",
            data={"username": "friend", "password": "friend-secret"},
            follow_redirects=False,
        )
        assert r_ok.status_code == 303
        assert auth_gate.AUTH_COOKIE_NAME in client.cookies

        r_api_ok = client.get("/api/desk/state")
        assert r_api_ok.status_code == 200

        # Logout clears cookie
        r_out = client.post("/logout", follow_redirects=False)
        assert r_out.status_code == 303
        assert client.get("/api/desk/state").status_code == 401

        # Single-login handoff from Streamlit unlocks Terminal cleanly
        handoff_tok = auth_gate.create_session_token("friend", ttl_seconds=120, purpose="handoff")
        r_handoff = client.get(f"/?auth_handoff={handoff_tok}", follow_redirects=False)
        assert r_handoff.status_code == 303
        assert r_handoff.headers["location"] == "/"
        assert r_handoff.headers.get("referrer-policy") == "no-referrer"
        assert r_handoff.headers.get("cache-control") == "no-store"
        assert client.get("/api/desk/state").status_code == 200

        # WebSocket /ws/market allowed when session cookie is active
        with client.websocket_connect("/ws/market") as ws:
            ws.send_json({"action": "ping"})
            assert ws.receive_json() == {"type": "pong"}

        # Oversized /login POST rejected with 413
        r_big = client.post("/login", content=b"x" * 5000, headers={"content-type": "application/x-www-form-urlencoded"})
        assert r_big.status_code == 413

        # Revoking user from MERIDIAN_AUTH_USERS immediately invalidates session cookie & handoff token
        assert client.get("/api/desk/state").status_code == 200
        monkeypatch.setenv("MERIDIAN_AUTH_USERS", "")
        assert client.get("/api/desk/state").status_code == 401
        r_revoked_handoff = client.get(f"/?auth_handoff={handoff_tok}", follow_redirects=False)
        assert r_revoked_handoff.status_code == 303
        assert r_revoked_handoff.headers["location"] == "/login"
        with pytest.raises(WebSocketDisconnect) as ws_exc:
            with client.websocket_connect("/ws/market"):
                pass
        assert ws_exc.value.code == 1008

        # Multi-hop X-Forwarded-Proto sets Secure cookie attribute on login
        monkeypatch.setenv("MERIDIAN_AUTH_USERS", f"friend:{hashed}")
        r_https = client.post(
            "/login",
            data={"username": "friend", "password": "friend-secret"},
            headers={"X-Forwarded-Proto": "HTTPS, http"},
            follow_redirects=False,
        )
        assert r_https.status_code == 303
        assert "secure" in r_https.headers.get("set-cookie", "").lower()


def test_auth_disabled_allows_local_access(tmp_path):
    app = create_app(cache=SQLiteTTLCache(str(tmp_path / "no_auth_cache.db")))
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/desk/state").status_code == 200
        with client.websocket_connect("/ws/market") as ws:
            ws.send_json({"action": "ping"})
            assert ws.receive_json() == {"type": "pong"}


def test_ws_market_rejects_unauthenticated_when_auth_enabled(monkeypatch, tmp_path):
    hashed = auth_gate.hash_password("friend-secret")
    monkeypatch.setenv("MERIDIAN_AUTH_ENABLED", "true")
    monkeypatch.setenv("MERIDIAN_AUTH_USERS", f"friend:{hashed}")
    monkeypatch.setenv("MERIDIAN_AUTH_SECRET", "shared-secret-ws")

    app = create_app(cache=SQLiteTTLCache(str(tmp_path / "ws_auth_cache.db")))
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as ws_exc:
            with client.websocket_connect("/ws/market"):
                pass
        assert ws_exc.value.code == 1008


def test_rate_limiter_prunes_stale_entries(monkeypatch):
    monkeypatch.setattr(auth_gate, "_MAX_FAILED_BUCKETS", 2)
    hashed = auth_gate.hash_password("pw")
    users = {"alice": hashed}
    assert auth_gate.authenticate_user("unknown1", "x", client_key="1.1.1.1", users=users)[0] is False
    assert auth_gate.authenticate_user("unknown2", "x", client_key="1.1.1.2", users=users)[0] is False
    # Force stale timestamps on existing buckets and trigger prune on next failure
    with auth_gate._RATE_LOCK:
        for k in list(auth_gate._FAILED_ATTEMPTS.keys()):
            auth_gate._FAILED_ATTEMPTS[k] = (1, 0.0, 0.0)
    assert auth_gate.authenticate_user("unknown3", "x", client_key="1.1.1.3", users=users)[0] is False
    with auth_gate._RATE_LOCK:
        assert len(auth_gate._FAILED_ATTEMPTS) == 1
