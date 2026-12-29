"""Offline tests for SQLiteTTLCache (WAL, TTL, thread safety) and AsyncTokenBucket."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from terminal.cache import AsyncTokenBucket, SQLiteTTLCache


def test_sqlite_ttl_cache_set_get_delete_and_stats(tmp_path):
    db_file = tmp_path / "cache.db"
    with SQLiteTTLCache(db_file) as cache:
        assert cache.get("missing") is None

        payload = {"symbol": "AAPL", "prices": [180.5, 181.25], "ok": True}
        cache.set("aapl:bars", payload, ttl_seconds=60)
        assert cache.get("aapl:bars") == payload

        # Overwrite existing key
        cache.set("aapl:bars", {"symbol": "AAPL", "v": 2}, ttl_seconds=60)
        assert cache.get("aapl:bars") == {"symbol": "AAPL", "v": 2}

        stats = cache.stats()
        assert stats["entries"] == 1
        assert stats["active_entries"] == 1
        assert stats["expired_entries"] == 0
        assert stats["hits"] == 2
        assert stats["misses"] == 1

        assert cache.delete("aapl:bars") is True
        assert cache.delete("aapl:bars") is False
        assert cache.get("aapl:bars") is None


def test_sqlite_ttl_cache_wal_mode_enabled(tmp_path):
    db_file = tmp_path / "wal_check.db"
    with SQLiteTTLCache(db_file) as cache:
        cache.set("k", "v", ttl_seconds=30)
        assert cache.stats()["journal_mode"] == "wal"

        # Verify directly via a separate sqlite3 connection
        conn = sqlite3.connect(str(db_file))
        try:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        finally:
            conn.close()
        assert str(mode).lower() == "wal"


def test_sqlite_ttl_cache_expiration_and_purge(tmp_path):
    db_file = tmp_path / "ttl.db"
    with SQLiteTTLCache(db_file) as cache:
        cache.set("expired_1", {"v": 1}, ttl_seconds=0.05)
        cache.set("expired_2", {"v": 2}, ttl_seconds=0.05)
        cache.set("live_key", {"v": 3}, ttl_seconds=60.0)

        time.sleep(0.12)

        # Direct get on expired_1 removes it and returns None
        assert cache.get("expired_1") is None
        # purge_expired removes remaining expired_2 but keeps live_key
        purged = cache.purge_expired()
        assert purged == 1
        assert cache.get("live_key") == {"v": 3}
        assert cache.stats()["entries"] == 1
        assert cache.stats()["expired_entries"] == 0


def test_sqlite_ttl_cache_concurrent_thread_safety(tmp_path):
    db_file = tmp_path / "threaded.db"
    cache = SQLiteTTLCache(db_file)
    errors = []

    def worker(worker_id: int) -> int:
        ok_reads = 0
        try:
            for i in range(40):
                key = f"w{worker_id}:k{i}"
                val = {"worker": worker_id, "idx": i}
                cache.set(key, val, ttl_seconds=30.0)
                got = cache.get(key)
                assert got == val
                ok_reads += 1
                if i % 10 == 0:
                    cache.purge_expired()
        except Exception as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)
        return ok_reads

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            counts = list(pool.map(worker, range(8)))
        assert not errors, f"Thread safety errors: {errors}"
        assert sum(counts) == 320
        assert cache.stats()["active_entries"] == 320
    finally:
        cache.close()


def test_async_token_bucket_burst_and_pacing():
    async def _run():
        # 1200 RPM = 20 tokens/sec, burst = 3
        bucket = AsyncTokenBucket(rate_per_minute=1200.0, burst=3)

        # Immediate burst of 3 via try_acquire succeeds; 4th fails
        assert bucket.try_acquire() is True
        assert bucket.try_acquire() is True
        assert bucket.try_acquire() is True
        assert bucket.try_acquire() is False

        # Requesting more than burst capacity is rejected
        assert bucket.try_acquire(tokens=4.0) is False
        with pytest.raises(ValueError):
            await bucket.acquire(tokens=4.0)

        # Next acquire() must wait for refill (~0.05s for 1 token at 20 tok/s)
        t0 = time.monotonic()
        waited = await bucket.acquire(tokens=1.0)
        elapsed = time.monotonic() - t0
        assert waited > 0.0
        assert elapsed >= 0.03

        # Fresh bucket allows instant burst via acquire() with zero wait
        fresh = AsyncTokenBucket(rate_per_minute=600.0, burst=2)
        assert await fresh.acquire() == 0.0
        assert await fresh.acquire() == 0.0

    asyncio.run(_run())


def test_async_token_bucket_invalid_init():
    with pytest.raises(ValueError):
        AsyncTokenBucket(rate_per_minute=0, burst=1)
    with pytest.raises(ValueError):
        AsyncTokenBucket(rate_per_minute=60, burst=0)
