"""Thread-safe SQLite WAL TTL cache and async token-bucket rate limiter."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from pydantic import BaseModel


def _json_default(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, Path):
        return str(obj)
    return str(obj)


class SQLiteTTLCache:
    """Thread-safe SQLite-backed TTL cache running in WAL journal mode."""

    def __init__(self, db_path: str | Path) -> None:
        self._raw_path = str(db_path)
        self.db_path = Path(db_path) if self._raw_path != ":memory:" else Path(":memory:")
        self._lock = threading.RLock()
        self._hits = 0
        self._misses = 0
        self._journal_mode = "unknown"

        if self._raw_path != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self._conn: Optional[sqlite3.Connection] = sqlite3.connect(
            self._raw_path,
            check_same_thread=False,
            timeout=10.0,
        )
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("PRAGMA journal_mode=WAL;").fetchone()
            self._journal_mode = str(row[0]).lower() if row else "unknown"
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cache_entries (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_cache_expires ON cache_entries(expires_at)"
            )
            conn.commit()

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(
                self._raw_path,
                check_same_thread=False,
                timeout=10.0,
            )
            self._init_schema()
        return self._conn

    def get(self, key: str) -> Optional[Any]:
        now = time.time()
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT value_json, expires_at FROM cache_entries WHERE key = ?",
                (key,),
            ).fetchone()
            if row is None:
                self._misses += 1
                return None

            value_json, expires_at = row
            if float(expires_at) <= now:
                conn.execute("DELETE FROM cache_entries WHERE key = ?", (key,))
                conn.commit()
                self._misses += 1
                return None

            self._hits += 1
            return json.loads(value_json)

    def set(self, key: str, value: Any, ttl_seconds: float) -> None:
        now = time.time()
        expires_at = now + float(ttl_seconds)
        payload = json.dumps(value, default=_json_default)
        with self._lock:
            conn = self._require_conn()
            conn.execute(
                """
                INSERT INTO cache_entries (key, value_json, created_at, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at
                """,
                (key, payload, now, expires_at),
            )
            conn.commit()

    def delete(self, key: str) -> bool:
        with self._lock:
            conn = self._require_conn()
            cur = conn.execute("DELETE FROM cache_entries WHERE key = ?", (key,))
            conn.commit()
            return cur.rowcount > 0

    def purge_expired(self) -> int:
        now = time.time()
        with self._lock:
            conn = self._require_conn()
            cur = conn.execute("DELETE FROM cache_entries WHERE expires_at <= ?", (now,))
            conn.commit()
            return int(cur.rowcount or 0)

    def stats(self) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            conn = self._require_conn()
            total = conn.execute("SELECT COUNT(*) FROM cache_entries").fetchone()[0]
            active = conn.execute(
                "SELECT COUNT(*) FROM cache_entries WHERE expires_at > ?",
                (now,),
            ).fetchone()[0]
            return {
                "db_path": self._raw_path,
                "journal_mode": self._journal_mode,
                "entries": int(total),
                "active_entries": int(active),
                "expired_entries": int(total - active),
                "hits": self._hits,
                "misses": self._misses,
            }

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> "SQLiteTTLCache":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class AsyncTokenBucket:
    """Async token-bucket rate limiter supporting burst capacity and smooth RPM pacing."""

    def __init__(self, rate_per_minute: float, burst: int) -> None:
        if rate_per_minute <= 0:
            raise ValueError("rate_per_minute must be positive")
        if burst < 1:
            raise ValueError("burst must be >= 1")

        self.rate_per_minute = float(rate_per_minute)
        self.rate_per_second = self.rate_per_minute / 60.0
        self.burst = int(burst)
        self.capacity = float(self.burst)
        self._tokens = float(self.burst)
        self._last_refill = time.monotonic()
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = max(0.0, now - self._last_refill)
        if elapsed > 0.0:
            self._tokens = min(self.capacity, self._tokens + elapsed * self.rate_per_second)
            self._last_refill = now

    def try_acquire(self, tokens: float = 1.0) -> bool:
        if tokens <= 0:
            return True
        if tokens > self.capacity:
            return False
        self._refill()
        if self._tokens >= tokens:
            self._tokens -= tokens
            return True
        return False

    async def acquire(self, tokens: float = 1.0) -> float:
        if tokens <= 0:
            return 0.0
        if tokens > self.capacity:
            raise ValueError(f"Requested tokens ({tokens}) exceeds burst capacity ({self.capacity})")

        waited = 0.0
        async with self._get_lock():
            while True:
                self._refill()
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return waited
                deficit = tokens - self._tokens
                sleep_for = deficit / self.rate_per_second
                await asyncio.sleep(sleep_for)
                waited += sleep_for
