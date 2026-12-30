"""Per-user encrypted BYOK API key vault (Supabase-backed with encrypted local fallback).

Zero third-party crypto dependencies: uses stdlib HMAC-SHA256 + SHA-256 stream cipher
(encrypt-then-MAC) keyed per-user via HKDF-style derivation from MERIDIAN_AUTH_SECRET
+ username so no user can view, decrypt, or overwrite another user's API keys.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from tools.auth_gate import get_auth_secret

PROJECT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_VAULT_DIR = PROJECT_DIR / "data" / "user_vault"
_SAFE_USER_RE = re.compile(r"[^A-Za-z0-9._-]")

# Curated BYOK provider catalog with direct clickable signup URLs
BYOK_PROVIDERS: Tuple[Dict[str, str], ...] = (
    {
        "env": "NVIDIA_API_KEY",
        "label": "NVIDIA NIM API Key",
        "url": "https://build.nvidia.com",
        "tier": "Free tier",
        "desc": "Primary reasoning & vision AI agents (Nemotron, Kimi)",
    },
    {
        "env": "GEMINI_API_KEY",
        "label": "Google Gemini API Key",
        "url": "https://aistudio.google.com/apikey",
        "tier": "Free tier",
        "desc": "Financial Copilot & backup AI synthesis",
    },
    {
        "env": "APCA_API_KEY_ID",
        "label": "Alpaca Paper API Key ID",
        "url": "https://app.alpaca.markets/signup",
        "tier": "Free paper",
        "desc": "Live US WebSocket quotes/bars & paper trading",
    },
    {
        "env": "APCA_API_SECRET_KEY",
        "label": "Alpaca Paper Secret Key",
        "url": "https://app.alpaca.markets/signup",
        "tier": "Free paper",
        "desc": "Paired secret for Alpaca Paper / IEX feed",
    },
    {
        "env": "FINNHUB_API_KEY",
        "label": "Finnhub API Key",
        "url": "https://finnhub.io/register",
        "tier": "Free tier",
        "desc": "Backup quotes, earnings, and company news",
    },
    {
        "env": "FRED_API_KEY",
        "label": "FRED Macro API Key",
        "url": "https://fredaccount.stlouisfed.org/apikeys",
        "tier": "Free",
        "desc": "Macro indicators & Treasury yield curves",
    },
    {
        "env": "SEC_EDGAR_USER_AGENT",
        "label": "SEC EDGAR Identity (Name email@domain.com)",
        "url": "https://www.sec.gov/os/accessing-edgar-data",
        "tier": "No signup",
        "desc": "Required User-Agent header for 10-K / 10-Q / 20-F filings",
    },
    {
        "env": "OPENROUTER_API_KEY",
        "label": "OpenRouter API Key (Optional)",
        "url": "https://openrouter.ai/keys",
        "tier": "Free / BYOK",
        "desc": "Multi-model LLM fallback router",
    },
    {
        "env": "AI_GATEWAY_API_KEY",
        "label": "Vercel AI Gateway Key (Optional)",
        "url": "https://vercel.com/ai-gateway",
        "tier": "Free $0",
        "desc": "Zero-cost fallback model routing",
    },
    {
        "env": "OPENAI_API_KEY",
        "label": "OpenAI API Key (Optional)",
        "url": "https://platform.openai.com/api-keys",
        "tier": "Optional",
        "desc": "Optional GPT fallback",
    },
    {
        "env": "MASSIVE_API_KEY",
        "label": "Massive / Polygon API Key (Optional)",
        "url": "https://massive.com",
        "tier": "Optional",
        "desc": "Optional Meridian Terminal market data feed",
    },
)

ALLOWED_BYOK_ENV_KEYS = frozenset(p["env"] for p in BYOK_PROVIDERS)


def _derive_user_keys(username: str, secret: Optional[str] = None) -> Tuple[bytes, bytes]:
    """Derive distinct encryption and MAC keys scoped strictly to (secret, username)."""
    master = (secret if secret is not None else get_auth_secret()).encode("utf-8")
    user_bytes = username.strip().lower().encode("utf-8")
    enc_key = hmac.new(master, b"meridian-vault-enc:" + user_bytes, hashlib.sha256).digest()
    mac_key = hmac.new(master, b"meridian-vault-mac:" + user_bytes, hashlib.sha256).digest()
    return enc_key, mac_key


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt_user_keys(
    username: str,
    keys: Dict[str, str],
    *,
    secret: Optional[str] = None,
) -> str:
    """Encrypt a user's API key dict using authenticated encrypt-then-MAC."""
    clean_user = (username or "").strip()
    if not clean_user:
        raise ValueError("Username is required.")
    filtered = {
        k: str(v).strip()
        for k, v in (keys or {}).items()
        if k in ALLOWED_BYOK_ENV_KEYS and str(v or "").strip()
    }
    plaintext = json.dumps(filtered, separators=(",", ":"), sort_keys=True).encode("utf-8")
    enc_key, mac_key = _derive_user_keys(clean_user, secret=secret)
    nonce = secrets.token_bytes(16)
    stream = _keystream(enc_key, nonce, len(plaintext))
    ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream))
    tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    blob = base64.urlsafe_b64encode(nonce + tag + ciphertext).decode("ascii")
    return f"v1${blob}"


def decrypt_user_keys(
    username: str,
    payload: str,
    *,
    secret: Optional[str] = None,
) -> Dict[str, str]:
    """Decrypt and authenticate a user's API key blob. Returns {} on mismatch/tamper."""
    clean_user = (username or "").strip()
    if not clean_user or not payload or not payload.startswith("v1$"):
        return {}
    try:
        raw = base64.urlsafe_b64decode(payload[3:].encode("ascii"))
        if len(raw) < 48:
            return {}
        nonce = raw[:16]
        tag = raw[16:48]
        ciphertext = raw[48:]
        enc_key, mac_key = _derive_user_keys(clean_user, secret=secret)
        expected_tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected_tag):
            return {}
        stream = _keystream(enc_key, nonce, len(ciphertext))
        plaintext = bytes(a ^ b for a, b in zip(ciphertext, stream))
        parsed = json.loads(plaintext.decode("utf-8"))
        if not isinstance(parsed, dict):
            return {}
        return {
            str(k): str(v).strip()
            for k, v in parsed.items()
            if str(k) in ALLOWED_BYOK_ENV_KEYS and str(v or "").strip()
        }
    except Exception:
        return {}


def _supabase_credentials() -> Tuple[str, str]:
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY") or "").strip()
    return url, key


def _local_vault_path(username: str, vault_dir: Optional[Path] = None) -> Path:
    base = (vault_dir or DEFAULT_VAULT_DIR).resolve()
    safe = _SAFE_USER_RE.sub("_", username.strip().lower())
    if not safe or safe in {".", ".."}:
        raise ValueError("Invalid username for vault storage.")
    target = (base / f"{safe}.enc").resolve()
    if base not in target.parents:
        raise ValueError("Vault path escapes base directory.")
    return target


def save_user_keys(
    username: str,
    keys: Dict[str, str],
    *,
    vault_dir: Optional[Path] = None,
    secret: Optional[str] = None,
) -> Tuple[bool, str]:
    """Persist encrypted user keys to Supabase (if configured) or local encrypted vault."""
    blob = encrypt_user_keys(username, keys, secret=secret)
    sb_url, sb_key = _supabase_credentials()
    if sb_url and sb_key:
        endpoint = f"{sb_url}/rest/v1/user_api_vault?on_conflict=username"
        body = json.dumps({"username": username.strip().lower(), "encrypted_keys": blob}).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body,
            method="POST",
            headers={
                "apikey": sb_key,
                "Authorization": f"Bearer {sb_key}",
                "Content-Type": "application/json",
                "Prefer": "resolution=merge-duplicates,return=minimal",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=5.0):
                return True, "Saved encrypted to Supabase."
        except Exception:
            # Fall back to local encrypted vault if Supabase table isn't created yet
            pass

    target = _local_vault_path(username, vault_dir=vault_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(blob, encoding="utf-8")
    return True, "Saved encrypted locally."


def load_user_keys(
    username: str,
    *,
    vault_dir: Optional[Path] = None,
    secret: Optional[str] = None,
) -> Dict[str, str]:
    """Load and decrypt only the given user's saved API keys."""
    clean_user = (username or "").strip()
    if not clean_user:
        return {}
    sb_url, sb_key = _supabase_credentials()
    if sb_url and sb_key:
        encoded_user = urllib.parse.quote(clean_user.lower(), safe="")
        endpoint = f"{sb_url}/rest/v1/user_api_vault?username=eq.{encoded_user}&select=encrypted_keys&limit=1"
        req = urllib.request.Request(
            endpoint,
            headers={
                "apikey": sb_key,
                "Authorization": f"Bearer {sb_key}",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                rows = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(rows, list) and rows:
                    blob = str(rows[0].get("encrypted_keys") or "")
                    if blob:
                        return decrypt_user_keys(clean_user, blob, secret=secret)
        except Exception:
            pass

    try:
        target = _local_vault_path(clean_user, vault_dir=vault_dir)
        if target.exists():
            return decrypt_user_keys(clean_user, target.read_text(encoding="utf-8").strip(), secret=secret)
    except Exception:
        return {}
    return {}


def clear_user_keys(
    username: str,
    *,
    vault_dir: Optional[Path] = None,
) -> bool:
    """Delete a user's saved encrypted API keys from Supabase and local vault."""
    clean_user = (username or "").strip()
    if not clean_user:
        return False
    sb_url, sb_key = _supabase_credentials()
    if sb_url and sb_key:
        encoded_user = urllib.parse.quote(clean_user.lower(), safe="")
        endpoint = f"{sb_url}/rest/v1/user_api_vault?username=eq.{encoded_user}"
        req = urllib.request.Request(
            endpoint,
            method="DELETE",
            headers={
                "apikey": sb_key,
                "Authorization": f"Bearer {sb_key}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=5.0):
                pass
        except Exception:
            pass
    try:
        target = _local_vault_path(clean_user, vault_dir=vault_dir)
        if target.exists():
            target.unlink()
    except Exception:
        pass
    return True


def mask_key_hint(value: str) -> str:
    """Return a non-sensitive masked suffix for UI status badges."""
    clean = (value or "").strip()
    if not clean:
        return ""
    if len(clean) <= 6:
        return "••••"
    return f"••••{clean[-4:]}"
