"""Shared User ID & Password authentication gate for Meridian Dashboard and Terminal.

Stdlib-only (hashlib.scrypt + HMAC-SHA256 signed session tokens) so it runs cleanly
in Docker/ARM64 without extra dependencies.

Environment variables (all optional; auth is OFF by default for local dev):
- MERIDIAN_AUTH_ENABLED=true|false
- MERIDIAN_AUTH_USERS=alice:scrypt$<salt>$<hash>,bob:scrypt$<salt>$<hash>
- MERIDIAN_AUTH_SECRET=<random-secret-shared-between-dashboard-and-terminal>

Generate a user entry from CLI:
    python -m tools.auth_gate create-user friend
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
import urllib.parse
from typing import Dict, Optional, Tuple

AUTH_COOKIE_NAME = "meridian_session"
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_MAX_FAILURES = 5
_LOCKOUT_SECONDS = 60.0

_EPHEMERAL_SECRET = secrets.token_urlsafe(32)
_DUMMY_HASH = ""
_RATE_LOCK = threading.Lock()
_FAILED_ATTEMPTS: Dict[str, Tuple[int, float, float]] = {}
_MAX_FAILED_BUCKETS = 1024


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def is_auth_enabled() -> bool:
    """Return True when MERIDIAN_AUTH_ENABLED is explicitly enabled."""
    raw = os.getenv("MERIDIAN_AUTH_ENABLED", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def get_auth_secret() -> str:
    """Return shared HMAC secret for session cookies and cross-app handoff tokens."""
    configured = os.getenv("MERIDIAN_AUTH_SECRET", "").strip()
    if configured:
        return configured
    # shortcut: falls back to process-local secret if unset; set MERIDIAN_AUTH_SECRET in .env to share sessions between Streamlit and Terminal
    return _EPHEMERAL_SECRET


def hash_password(password: str, *, salt: Optional[bytes] = None) -> str:
    """Hash a plaintext password using salted scrypt."""
    if not isinstance(password, str) or not password:
        raise ValueError("Password must be a non-empty string.")
    salt_bytes = salt if salt is not None else secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt_bytes,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${_b64u_encode(salt_bytes)}${_b64u_encode(dk)}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored scrypt hash in constant time."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.strip().split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    try:
        salt_bytes = _b64u_decode(parts[1])
        expected_dk = _b64u_decode(parts[2])
        actual_dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt_bytes,
            n=_SCRYPT_N,
            r=_SCRYPT_R,
            p=_SCRYPT_P,
            dklen=len(expected_dk),
        )
        return hmac.compare_digest(actual_dk, expected_dk)
    except Exception:
        return False


def parse_auth_users(raw: Optional[str] = None) -> Dict[str, str]:
    """Parse MERIDIAN_AUTH_USERS entries of the form 'username:scrypt$salt$hash'."""
    text = raw if raw is not None else os.getenv("MERIDIAN_AUTH_USERS", "")
    users: Dict[str, str] = {}
    if not text or not text.strip():
        return users
    normalized = text.replace("\n", ",").replace(";", ",")
    for entry in normalized.split(","):
        item = entry.strip()
        if not item or ":" not in item:
            continue
        username, hashed = item.split(":", 1)
        clean_user = username.strip()
        clean_hash = hashed.strip()
        if clean_user and clean_hash.startswith("scrypt$"):
            users[clean_user] = clean_hash
    return users


def reset_rate_limiter() -> None:
    """Clear in-memory failed login counters (used in tests)."""
    with _RATE_LOCK:
        _FAILED_ATTEMPTS.clear()


def _get_dummy_hash() -> str:
    global _DUMMY_HASH
    if not _DUMMY_HASH:
        _DUMMY_HASH = hash_password("meridian-dummy-timing-guard", salt=b"0123456789abcdef")
    return _DUMMY_HASH


def _prune_failed_attempts_locked(now: float) -> None:
    """Drop expired lockouts and stale single-failure buckets to bound memory."""
    expired = [
        key
        for key, (_fails, until, last_seen) in _FAILED_ATTEMPTS.items()
        if (until > 0 and until <= now) or (until == 0.0 and now - last_seen > _LOCKOUT_SECONDS)
    ]
    for key in expired:
        _FAILED_ATTEMPTS.pop(key, None)


def authenticate_user(
    username: str,
    password: str,
    *,
    client_key: str = "global",
    users: Optional[Dict[str, str]] = None,
) -> Tuple[bool, str]:
    """Verify credentials with constant-time password check and basic brute-force lockout."""
    clean_user = (username or "").strip()
    now = time.monotonic()
    bucket_key = f"{client_key}:{clean_user.lower()}"

    with _RATE_LOCK:
        fails, until, _last_seen = _FAILED_ATTEMPTS.get(bucket_key, (0, 0.0, 0.0))
        if until > now:
            wait_s = max(1, int(until - now))
            return False, f"Too many failed attempts. Try again in {wait_s}s."

    user_map = users if users is not None else parse_auth_users()
    if not user_map:
        return False, "Authentication is enabled, but MERIDIAN_AUTH_USERS is not configured."

    stored_hash = user_map.get(clean_user)
    if stored_hash is None:
        # Equalize timing for unknown usernames
        verify_password(password or "x", _get_dummy_hash())
        ok = False
    else:
        ok = verify_password(password or "", stored_hash)

    with _RATE_LOCK:
        if ok:
            _FAILED_ATTEMPTS.pop(bucket_key, None)
            return True, ""
        if len(_FAILED_ATTEMPTS) >= _MAX_FAILED_BUCKETS:
            _prune_failed_attempts_locked(now)
        fails, _prev_until, _last_seen = _FAILED_ATTEMPTS.get(bucket_key, (0, 0.0, 0.0))
        fails += 1
        lock_until = (now + _LOCKOUT_SECONDS) if fails >= _MAX_FAILURES else 0.0
        _FAILED_ATTEMPTS[bucket_key] = (fails if fails < _MAX_FAILURES else 0, lock_until, now)

    return False, "Invalid User ID or password."


def create_session_token(
    username: str,
    *,
    ttl_seconds: int = 43200,
    purpose: str = "session",
    secret: Optional[str] = None,
) -> str:
    """Create an HMAC-SHA256 signed session or handoff token."""
    payload = {
        "u": str(username).strip(),
        "p": str(purpose),
        "exp": int(time.time()) + max(10, int(ttl_seconds)),
    }
    raw_payload = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    encoded_payload = _b64u_encode(raw_payload)
    key = (secret if secret is not None else get_auth_secret()).encode("utf-8")
    sig = hmac.new(key, encoded_payload.encode("ascii"), hashlib.sha256).digest()
    return f"{encoded_payload}.{_b64u_encode(sig)}"


def verify_session_token(
    token: str,
    *,
    expected_purpose: str = "session",
    secret: Optional[str] = None,
) -> Optional[str]:
    """Verify a signed token and return its username if valid and unexpired."""
    if not token or "." not in token:
        return None
    parts = token.strip().split(".", 1)
    if len(parts) != 2:
        return None
    encoded_payload, encoded_sig = parts
    try:
        key = (secret if secret is not None else get_auth_secret()).encode("utf-8")
        expected_sig = hmac.new(key, encoded_payload.encode("ascii"), hashlib.sha256).digest()
        provided_sig = _b64u_decode(encoded_sig)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return None
        payload = json.loads(_b64u_decode(encoded_payload).decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        if payload.get("p") != expected_purpose:
            return None
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        username = str(payload.get("u") or "").strip()
        return username or None
    except Exception:
        return None


def build_handoff_url(base_url: str, username: str, *, ttl_seconds: int = 300) -> str:
    """Attach a short-lived signed auth_handoff query parameter to a terminal URL."""
    token = create_session_token(username, ttl_seconds=ttl_seconds, purpose="handoff")
    parsed = urllib.parse.urlparse(base_url)
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    query_pairs = [(k, v) for k, v in query_pairs if k != "auth_handoff"]
    query_pairs.append(("auth_handoff", token))
    new_query = urllib.parse.urlencode(query_pairs)
    return urllib.parse.urlunparse(parsed._replace(query=new_query))


def _cli(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] != "create-user" or len(argv) < 3:
        print("Usage: python -m tools.auth_gate create-user <username> [password]")
        return 1
    username = argv[2].strip()
    if not username or ":" in username or "," in username or ";" in username:
        print("Error: username must be non-empty and cannot contain ':', ',', or ';'.")
        return 1
    password = argv[3] if len(argv) >= 4 else secrets.token_urlsafe(14)
    hashed = hash_password(password)
    secret = secrets.token_urlsafe(32)
    print(f"Username : {username}")
    print(f"Password : {password}")
    print("\nAdd these lines to your untracked .env file:")
    print("MERIDIAN_AUTH_ENABLED=true")
    print(f"MERIDIAN_AUTH_USERS={username}:{hashed}")
    print(f"MERIDIAN_AUTH_SECRET={secret}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv))
