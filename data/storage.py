"""
data/storage.py - Unified Persistence Backend (Supabase PostgreSQL Primary + Local SQLite Fallback)
Centralizes all cache, historical sentiment snapshot, and signal_ledger persistence so no raw
sqlite3 calls leak into ingestion, ledger, screener, backtest, or UI modules.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import sqlite3
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from dotenv import load_dotenv
    load_dotenv(override=False)
except Exception:
    pass

try:
    import streamlit as st
    HAS_STREAMLIT = True
except ImportError:
    HAS_STREAMLIT = False


logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "sentiment_cache.db"


def _resolve_secret(key: str) -> str:
    """Resolve configuration value from os.environ first, falling back to st.secrets."""
    val = os.environ.get(key, "").strip()
    if val:
        return val
    if HAS_STREAMLIT:
        try:
            if key in st.secrets:
                return str(st.secrets[key] or "").strip()
        except Exception:
            pass
    return ""


def get_supabase_credentials() -> tuple[str, str]:
    """Return `(supabase_url, service_role_or_api_key)` accepting SUPABASE_SERVICE_ROLE_KEY or SUPABASE_KEY."""
    url = _resolve_secret("SUPABASE_URL")
    key = _resolve_secret("SUPABASE_SERVICE_ROLE_KEY") or _resolve_secret("SUPABASE_KEY")
    return url, key


def _create_supabase_client_uncached(url: str, key: str) -> Any:
    from supabase import create_client  # type: ignore
    return create_client(url, key)


_CLI_SUPABASE_SINGLETON: Dict[str, Any] = {}

if HAS_STREAMLIT:
    @st.cache_resource(show_spinner=False)
    def get_supabase_client(url: str, key: str) -> Any:
        return _create_supabase_client_uncached(url, key)
else:
    def get_supabase_client(url: str, key: str) -> Any:
        cache_id = f"{url}::{key[:12]}"
        if cache_id not in _CLI_SUPABASE_SINGLETON:
            _CLI_SUPABASE_SINGLETON[cache_id] = _create_supabase_client_uncached(url, key)
        return _CLI_SUPABASE_SINGLETON[cache_id]


# -----------------------------------------------------------------------------
# Abstract Storage Interface
# -----------------------------------------------------------------------------
class StorageBackend(ABC):
    """Unified interface shared by SupabaseStorage and SQLiteStorage."""

    backend_name: str = "Storage"

    @abstractmethod
    def get_cached_sentiment(self, cache_key: str, ttl_hours: int = 6) -> Optional[Dict[str, Any]]:
        ...

    @abstractmethod
    def set_cached_sentiment(self, cache_key: str, ticker: str, payload: Dict[str, Any]) -> None:
        ...

    @abstractmethod
    def upsert_sentiment_snapshot(
        self,
        ticker: str,
        snapshot_date: str,
        price: Optional[float],
        retail: float,
        specialist: float,
        volume: int,
    ) -> None:
        ...

    @abstractmethod
    def get_sentiment_history(self, ticker: str, days: int = 30) -> List[Dict[str, Any]]:
        ...

    @abstractmethod
    def record_signal(self, signal: Dict[str, Any]) -> None:
        ...

    @abstractmethod
    def fetch_signals(self, include_demo: bool = False) -> List[Dict[str, Any]]:
        ...

    @abstractmethod
    def clear_demo_signals(self) -> int:
        ...


# -----------------------------------------------------------------------------
# Local SQLite Implementation (Fallback & Isolated Test DB)
# -----------------------------------------------------------------------------
class SQLiteStorage(StorageBackend):
    """Local SQLite persistence backed by `data/sentiment_cache.db`."""

    backend_name: str = "Local SQLite"

    def __init__(self, db_path: Path = DEFAULT_DB_PATH):
        self.db_path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sentiment_cache (
                cache_key TEXT PRIMARY KEY,
                ticker TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                fetched_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sentiment_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                snapshot_date TEXT NOT NULL,
                price REAL,
                retail_sentiment REAL NOT NULL,
                specialist_sentiment REAL NOT NULL,
                post_volume INTEGER DEFAULT 0,
                updated_at TEXT NOT NULL,
                UNIQUE(ticker, snapshot_date)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS signal_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_date TEXT NOT NULL,
                run_timestamp TEXT NOT NULL,
                ticker TEXT NOT NULL,
                entry_price REAL,
                conviction_score INTEGER NOT NULL,
                stance TEXT NOT NULL,
                retail_sentiment REAL NOT NULL,
                specialist_sentiment REAL NOT NULL,
                divergence_spread REAL NOT NULL,
                divergence_regime TEXT NOT NULL,
                sentiment_velocity_7d REAL NOT NULL,
                is_demo INTEGER NOT NULL DEFAULT 0,
                UNIQUE(ticker, signal_date, is_demo)
            )
            """
        )
        conn.commit()
        return conn

    def get_cached_sentiment(self, cache_key: str, ttl_hours: int = 6) -> Optional[Dict[str, Any]]:
        try:
            conn = self._connect()
            row = conn.execute(
                "SELECT payload_json, fetched_at FROM sentiment_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            conn.close()
            if not row:
                return None
            payload_raw, fetched_str = row
            fetched_dt = datetime.datetime.fromisoformat(fetched_str)
            if fetched_dt.tzinfo is None:
                fetched_dt = fetched_dt.replace(tzinfo=datetime.timezone.utc)
            if (datetime.datetime.now(datetime.timezone.utc) - fetched_dt).total_seconds() > (ttl_hours * 3600):
                return None
            parsed = json.loads(payload_raw)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    def set_cached_sentiment(self, cache_key: str, ticker: str, payload: Dict[str, Any]) -> None:
        try:
            now_iso = str(payload.get("fetched_at") or payload.get("generated_at") or datetime.datetime.now(datetime.timezone.utc).isoformat())
            conn = self._connect()
            conn.execute(
                """
                INSERT INTO sentiment_cache (cache_key, ticker, payload_json, fetched_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    ticker = excluded.ticker,
                    payload_json = excluded.payload_json,
                    fetched_at = excluded.fetched_at
                """,
                (cache_key, ticker.strip().upper(), json.dumps(payload), now_iso),
            )
            conn.commit()
            conn.close()
        except Exception as exc:
            logger.warning("SQLite set_cached_sentiment failed: %s", exc)

    def upsert_sentiment_snapshot(
        self,
        ticker: str,
        snapshot_date: str,
        price: Optional[float],
        retail: float,
        specialist: float,
        volume: int,
    ) -> None:
        sym = ticker.strip().upper()
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        try:
            conn = self._connect()
            conn.execute(
                """
                INSERT INTO sentiment_snapshots (ticker, snapshot_date, price, retail_sentiment, specialist_sentiment, post_volume, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticker, snapshot_date) DO UPDATE SET
                    price = COALESCE(excluded.price, sentiment_snapshots.price),
                    retail_sentiment = excluded.retail_sentiment,
                    specialist_sentiment = excluded.specialist_sentiment,
                    post_volume = excluded.post_volume,
                    updated_at = excluded.updated_at
                """,
                (sym, snapshot_date, price, float(retail), float(specialist), int(volume), now_iso),
            )
            conn.commit()
            conn.close()
        except Exception as exc:
            logger.warning("SQLite upsert_sentiment_snapshot failed: %s", exc)

    def get_sentiment_history(self, ticker: str, days: int = 30) -> List[Dict[str, Any]]:
        sym = ticker.strip().upper()
        try:
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT snapshot_date, ticker, price, retail_sentiment, specialist_sentiment, post_volume
                FROM sentiment_snapshots
                WHERE ticker = ?
                ORDER BY snapshot_date ASC
                LIMIT ?
                """,
                (sym, int(days)),
            ).fetchall()
            # Graceful read-compatibility if prior pre-migration sentiment_history table has rows
            if not rows:
                has_legacy = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='sentiment_history'"
                ).fetchone()
                if has_legacy:
                    rows = conn.execute(
                        """
                        SELECT date, ticker, price, retail_sentiment, specialist_sentiment, post_volume
                        FROM sentiment_history
                        WHERE ticker = ?
                        ORDER BY date ASC
                        LIMIT ?
                        """,
                        (sym, int(days)),
                    ).fetchall()
            conn.close()
            return [
                {
                    "date": r[0],
                    "ticker": r[1],
                    "price": r[2],
                    "retail_sentiment": float(r[3]),
                    "specialist_sentiment": float(r[4]),
                    "post_volume": int(r[5]),
                }
                for r in rows
            ]
        except Exception:
            return []

    def record_signal(self, signal: Dict[str, Any]) -> None:
        conn = self._connect()
        try:
            is_demo_int = 1 if bool(signal.get("is_demo", False)) else 0
            conn.execute(
                """
                INSERT INTO signal_ledger (
                    signal_date, run_timestamp, ticker, entry_price,
                    conviction_score, stance, retail_sentiment, specialist_sentiment,
                    divergence_spread, divergence_regime, sentiment_velocity_7d, is_demo
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticker, signal_date, is_demo) DO UPDATE SET
                    run_timestamp = excluded.run_timestamp,
                    entry_price = COALESCE(excluded.entry_price, signal_ledger.entry_price),
                    conviction_score = excluded.conviction_score,
                    stance = excluded.stance,
                    retail_sentiment = excluded.retail_sentiment,
                    specialist_sentiment = excluded.specialist_sentiment,
                    divergence_spread = excluded.divergence_spread,
                    divergence_regime = excluded.divergence_regime,
                    sentiment_velocity_7d = excluded.sentiment_velocity_7d
                """,
                (
                    signal["signal_date"],
                    signal["run_timestamp"],
                    str(signal["ticker"]).strip().upper(),
                    signal.get("entry_price"),
                    int(signal["conviction_score"]),
                    str(signal["stance"]),
                    float(signal["retail_sentiment"]),
                    float(signal["specialist_sentiment"]),
                    float(signal["divergence_spread"]),
                    str(signal["divergence_regime"]),
                    float(signal.get("sentiment_velocity_7d", 0.0)),
                    is_demo_int,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def fetch_signals(self, include_demo: bool = False) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            sql = (
                "SELECT id, signal_date, run_timestamp, ticker, entry_price, conviction_score, stance, "
                "retail_sentiment, specialist_sentiment, divergence_spread, divergence_regime, "
                "sentiment_velocity_7d, is_demo FROM signal_ledger "
            )
            if not include_demo:
                sql += "WHERE is_demo = 0 "
            sql += "ORDER BY signal_date DESC, id DESC"
            rows = conn.execute(sql).fetchall()
        finally:
            conn.close()

        return [
            {
                "id": r[0],
                "signal_date": r[1],
                "run_timestamp": r[2],
                "ticker": r[3],
                "entry_price": r[4],
                "conviction_score": int(r[5]),
                "stance": r[6],
                "retail_sentiment": float(r[7]),
                "specialist_sentiment": float(r[8]),
                "divergence_spread": float(r[9]),
                "divergence_regime": r[10],
                "sentiment_velocity_7d": float(r[11]),
                "is_demo": bool(r[12]),
            }
            for r in rows
        ]

    def clear_demo_signals(self) -> int:
        conn = self._connect()
        try:
            cur = conn.execute("DELETE FROM signal_ledger WHERE is_demo = 1")
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()


# -----------------------------------------------------------------------------
# Supabase PostgreSQL Implementation
# -----------------------------------------------------------------------------
class SupabaseStorage(StorageBackend):
    """Supabase PostgreSQL storage backend over HTTPS via official `supabase` SDK."""

    backend_name: str = "Supabase PostgreSQL"

    def __init__(self, url: str, key: str, client: Any = None):
        self.url = url
        self.key = key
        self.client = client if client is not None else get_supabase_client(url, key)

    def _run_with_retry(self, fn_call, op_name: str):
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            try:
                return fn_call()
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.3)
        logger.warning("Supabase %s failed after retries: %s", op_name, last_exc)
        return None

    def get_cached_sentiment(self, cache_key: str, ttl_hours: int = 6) -> Optional[Dict[str, Any]]:
        resp = self._run_with_retry(
            lambda: self.client.table("sentiment_cache")
            .select("payload, cached_at")
            .eq("cache_key", cache_key)
            .limit(1)
            .execute(),
            "get_cached_sentiment",
        )
        rows = getattr(resp, "data", None) or []
        if not rows:
            return None
        row = rows[0]
        cached_at_str = str(row.get("cached_at") or "").replace("Z", "+00:00")
        try:
            cached_dt = datetime.datetime.fromisoformat(cached_at_str)
            if cached_dt.tzinfo is None:
                cached_dt = cached_dt.replace(tzinfo=datetime.timezone.utc)
            if (datetime.datetime.now(datetime.timezone.utc) - cached_dt).total_seconds() > (ttl_hours * 3600):
                return None
        except Exception:
            return None
        payload = row.get("payload")
        return payload if isinstance(payload, dict) else None

    def set_cached_sentiment(self, cache_key: str, ticker: str, payload: Dict[str, Any]) -> None:
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        record = {
            "cache_key": cache_key,
            "ticker": ticker.strip().upper(),
            "payload": payload,
            "cached_at": now_iso,
        }
        self._run_with_retry(
            lambda: self.client.table("sentiment_cache").upsert(record, on_conflict="cache_key").execute(),
            "set_cached_sentiment",
        )

    def upsert_sentiment_snapshot(
        self,
        ticker: str,
        snapshot_date: str,
        price: Optional[float],
        retail: float,
        specialist: float,
        volume: int,
    ) -> None:
        record = {
            "ticker": ticker.strip().upper(),
            "snapshot_date": snapshot_date,
            "price": price,
            "retail_sentiment": float(retail),
            "specialist_sentiment": float(specialist),
            "post_volume": int(volume),
            "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        self._run_with_retry(
            lambda: self.client.table("sentiment_snapshots")
            .upsert(record, on_conflict="ticker,snapshot_date")
            .execute(),
            "upsert_sentiment_snapshot",
        )

    def get_sentiment_history(self, ticker: str, days: int = 30) -> List[Dict[str, Any]]:
        sym = ticker.strip().upper()
        resp = self._run_with_retry(
            lambda: self.client.table("sentiment_snapshots")
            .select("snapshot_date, ticker, price, retail_sentiment, specialist_sentiment, post_volume")
            .eq("ticker", sym)
            .order("snapshot_date", desc=False)
            .limit(int(days))
            .execute(),
            "get_sentiment_history",
        )
        rows = getattr(resp, "data", None) or []
        return [
            {
                "date": str(r["snapshot_date"]),
                "ticker": str(r["ticker"]),
                "price": r.get("price"),
                "retail_sentiment": float(r.get("retail_sentiment") or 0.0),
                "specialist_sentiment": float(r.get("specialist_sentiment") or 0.0),
                "post_volume": int(r.get("post_volume") or 0),
            }
            for r in rows
        ]

    def record_signal(self, signal: Dict[str, Any]) -> None:
        payload = {
            "signal_date": signal["signal_date"],
            "run_timestamp": signal["run_timestamp"],
            "ticker": str(signal["ticker"]).strip().upper(),
            "entry_price": signal.get("entry_price"),
            "conviction_score": int(signal["conviction_score"]),
            "stance": str(signal["stance"]),
            "retail_sentiment": float(signal["retail_sentiment"]),
            "specialist_sentiment": float(signal["specialist_sentiment"]),
            "divergence_spread": float(signal["divergence_spread"]),
            "divergence_regime": str(signal["divergence_regime"]),
            "sentiment_velocity_7d": float(signal.get("sentiment_velocity_7d", 0.0)),
            "is_demo": bool(signal.get("is_demo", False)),
        }
        self._run_with_retry(
            lambda: self.client.table("signal_ledger")
            .upsert(payload, on_conflict="ticker,signal_date,is_demo")
            .execute(),
            "record_signal",
        )

    def fetch_signals(self, include_demo: bool = False) -> List[Dict[str, Any]]:
        def _query():
            q = self.client.table("signal_ledger").select("*")
            if not include_demo:
                q = q.eq("is_demo", False)
            return q.order("signal_date", desc=True).order("id", desc=True).execute()

        resp = self._run_with_retry(_query, "fetch_signals")
        rows = getattr(resp, "data", None) or []
        return [
            {
                "id": r.get("id"),
                "signal_date": str(r["signal_date"]),
                "run_timestamp": str(r.get("run_timestamp") or ""),
                "ticker": str(r["ticker"]),
                "entry_price": r.get("entry_price"),
                "conviction_score": int(r["conviction_score"]),
                "stance": str(r["stance"]),
                "retail_sentiment": float(r.get("retail_sentiment") or 0.0),
                "specialist_sentiment": float(r.get("specialist_sentiment") or 0.0),
                "divergence_spread": float(r.get("divergence_spread") or 0.0),
                "divergence_regime": str(r["divergence_regime"]),
                "sentiment_velocity_7d": float(r.get("sentiment_velocity_7d") or 0.0),
                "is_demo": bool(r.get("is_demo", False)),
            }
            for r in rows
        ]

    def clear_demo_signals(self) -> int:
        resp = self._run_with_retry(
            lambda: self.client.table("signal_ledger").delete().eq("is_demo", True).execute(),
            "clear_demo_signals",
        )
        rows = getattr(resp, "data", None) or []
        return len(rows)

    def batch_upsert_table(
        self,
        table_name: str,
        rows: List[Dict[str, Any]],
        on_conflict: str,
        batch_size: int = 100,
    ) -> int:
        """Upsert rows in batches of `batch_size` (used by migration CLI)."""
        if not rows:
            return 0
        total = 0
        for i in range(0, len(rows), batch_size):
            chunk = rows[i : i + batch_size]
            self.client.table(table_name).upsert(chunk, on_conflict=on_conflict).execute()
            total += len(chunk)
        return total


# -----------------------------------------------------------------------------
# Factory Function
# -----------------------------------------------------------------------------
def _check_supabase_reachable(url: str, key: str) -> Optional[SupabaseStorage]:
    try:
        client = get_supabase_client(url, key)
        client.table("sentiment_cache").select("cache_key").limit(1).execute()
        return SupabaseStorage(url=url, key=key, client=client)
    except Exception as exc:
        logger.warning("Supabase unavailable (%s); falling back cleanly to Local SQLite.", exc)
        return None


if HAS_STREAMLIT:
    @st.cache_resource(show_spinner=False)
    def _cached_default_storage(url: str, key: str) -> StorageBackend:
        if url and key:
            supa = _check_supabase_reachable(url, key)
            if supa is not None:
                return supa
        return SQLiteStorage(DEFAULT_DB_PATH)
else:
    def _cached_default_storage(url: str, key: str) -> StorageBackend:
        if url and key:
            supa = _check_supabase_reachable(url, key)
            if supa is not None:
                return supa
        return SQLiteStorage(DEFAULT_DB_PATH)


def get_storage(db_path: Optional[Path] = None) -> StorageBackend:
    """
    Factory returning `SupabaseStorage` when valid credentials exist and are reachable,
    else `SQLiteStorage`. Explicit non-default `db_path` returns isolated `SQLiteStorage(db_path)`
    for unit tests.
    """
    if db_path is not None and Path(db_path).resolve() != DEFAULT_DB_PATH.resolve():
        return SQLiteStorage(Path(db_path))
    url, key = get_supabase_credentials()
    return _cached_default_storage(url, key)
