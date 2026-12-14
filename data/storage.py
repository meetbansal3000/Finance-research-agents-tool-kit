"""
data/storage.py - Unified Persistence Backend (Supabase PostgreSQL Primary + Local SQLite Fallback)
Centralizes all cache, historical sentiment snapshot, signal_ledger, and trade_ledger persistence
so no raw sqlite3 calls leak into ingestion, ledger, screener, backtest, or UI modules.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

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
SUPABASE_RETRY_COOLDOWN_SECONDS = 60.0


class StorageWriteError(RuntimeError):
    """Raised when a critical persistence write fails on the active storage backend."""


class StorageUnavailableError(RuntimeError):
    """Raised when strict_cloud=True and the configured cloud storage backend is unreachable."""


def get_tenant_id(tenant_id: Optional[str] = None) -> str:
    """Resolve active tenant_id from explicit argument or TENANT_ID environment/secret."""
    if tenant_id is not None and str(tenant_id).strip():
        return str(tenant_id).strip()
    resolved = _resolve_secret("TENANT_ID")
    return resolved or "default"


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

    @abstractmethod
    def record_trade(self, trade: Dict[str, Any]) -> None:
        ...

    @abstractmethod
    def fetch_trades(
        self,
        mode: Optional[str] = None,
        ticker: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        ...


# -----------------------------------------------------------------------------
# Local SQLite Implementation (Fallback & Isolated Test DB)
# -----------------------------------------------------------------------------
class SQLiteStorage(StorageBackend):
    """Local SQLite persistence backed by `data/sentiment_cache.db` with WAL mode."""

    backend_name: str = "Local SQLite"

    def __init__(self, db_path: Path = DEFAULT_DB_PATH, tenant_id: Optional[str] = None):
        self.db_path = Path(db_path)
        self.tenant_id = get_tenant_id(tenant_id)
        self._init_schema()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _ensure_tenant_column(self, conn: sqlite3.Connection, table_name: str, unique_cols: str, idx_name: str) -> None:
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}
        if "tenant_id" not in cols:
            conn.execute(f"ALTER TABLE {table_name} ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")
            conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {idx_name} ON {table_name} ({unique_cols})")

    def _init_schema(self) -> None:
        with self._connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sentiment_cache (
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    cache_key TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, cache_key)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sentiment_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    ticker TEXT NOT NULL,
                    snapshot_date TEXT NOT NULL,
                    price REAL,
                    retail_sentiment REAL NOT NULL,
                    specialist_sentiment REAL NOT NULL,
                    post_volume INTEGER DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    UNIQUE(tenant_id, ticker, snapshot_date)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS signal_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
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
                    UNIQUE(tenant_id, ticker, signal_date, is_demo)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trade_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    client_order_id TEXT NOT NULL,
                    executed_at TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity REAL NOT NULL,
                    entry_price REAL,
                    stop_loss REAL,
                    take_profit REAL,
                    status TEXT NOT NULL DEFAULT 'SUBMITTED',
                    strategy_name TEXT,
                    rationale TEXT,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    UNIQUE(tenant_id, client_order_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS portfolio_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    snapshot_at TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    equity REAL NOT NULL,
                    cash REAL NOT NULL,
                    buying_power REAL,
                    positions_json TEXT NOT NULL DEFAULT '[]'
                )
                """
            )
            # Migrate pre-Phase-2 SQLite tables that lack tenant_id
            self._ensure_tenant_column(
                conn, "sentiment_cache", "tenant_id, cache_key", "idx_sqlite_sentiment_cache_tenant_key"
            )
            self._ensure_tenant_column(
                conn,
                "sentiment_snapshots",
                "tenant_id, ticker, snapshot_date",
                "idx_sqlite_sentiment_snapshots_tenant_key",
            )
            self._ensure_tenant_column(
                conn,
                "signal_ledger",
                "tenant_id, ticker, signal_date, is_demo",
                "idx_sqlite_signal_ledger_tenant_key",
            )

    def get_cached_sentiment(self, cache_key: str, ttl_hours: int = 6) -> Optional[Dict[str, Any]]:
        try:
            with self._connection() as conn:
                row = conn.execute(
                    "SELECT payload_json, fetched_at FROM sentiment_cache WHERE tenant_id = ? AND cache_key = ?",
                    (self.tenant_id, cache_key),
                ).fetchone()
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
            now_iso = str(
                payload.get("fetched_at")
                or payload.get("generated_at")
                or datetime.datetime.now(datetime.timezone.utc).isoformat()
            )
            with self._connection() as conn:
                conn.execute(
                    """
                    INSERT INTO sentiment_cache (tenant_id, cache_key, ticker, payload_json, fetched_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, cache_key) DO UPDATE SET
                        ticker = excluded.ticker,
                        payload_json = excluded.payload_json,
                        fetched_at = excluded.fetched_at
                    """,
                    (self.tenant_id, cache_key, ticker.strip().upper(), json.dumps(payload), now_iso),
                )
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
            with self._connection() as conn:
                conn.execute(
                    """
                    INSERT INTO sentiment_snapshots (
                        tenant_id, ticker, snapshot_date, price, retail_sentiment,
                        specialist_sentiment, post_volume, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, ticker, snapshot_date) DO UPDATE SET
                        price = COALESCE(excluded.price, sentiment_snapshots.price),
                        retail_sentiment = excluded.retail_sentiment,
                        specialist_sentiment = excluded.specialist_sentiment,
                        post_volume = excluded.post_volume,
                        updated_at = excluded.updated_at
                    """,
                    (self.tenant_id, sym, snapshot_date, price, float(retail), float(specialist), int(volume), now_iso),
                )
        except Exception as exc:
            raise StorageWriteError(f"SQLite upsert_sentiment_snapshot failed: {exc}") from exc

    def get_sentiment_history(self, ticker: str, days: int = 30) -> List[Dict[str, Any]]:
        sym = ticker.strip().upper()
        try:
            with self._connection() as conn:
                rows = conn.execute(
                    """
                    SELECT snapshot_date, ticker, price, retail_sentiment, specialist_sentiment, post_volume
                    FROM sentiment_snapshots
                    WHERE tenant_id = ? AND ticker = ?
                    ORDER BY snapshot_date DESC
                    LIMIT ?
                    """,
                    (self.tenant_id, sym, int(days)),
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
                            ORDER BY date DESC
                            LIMIT ?
                            """,
                            (sym, int(days)),
                        ).fetchall()
            rows = list(reversed(rows))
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
        try:
            is_demo_int = 1 if bool(signal.get("is_demo", False)) else 0
            with self._connection() as conn:
                conn.execute(
                    """
                    INSERT INTO signal_ledger (
                        tenant_id, signal_date, run_timestamp, ticker, entry_price,
                        conviction_score, stance, retail_sentiment, specialist_sentiment,
                        divergence_spread, divergence_regime, sentiment_velocity_7d, is_demo
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, ticker, signal_date, is_demo) DO UPDATE SET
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
                        self.tenant_id,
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
        except Exception as exc:
            raise StorageWriteError(f"SQLite record_signal failed: {exc}") from exc

    def fetch_signals(self, include_demo: bool = False) -> List[Dict[str, Any]]:
        with self._connection() as conn:
            sql = (
                "SELECT id, signal_date, run_timestamp, ticker, entry_price, conviction_score, stance, "
                "retail_sentiment, specialist_sentiment, divergence_spread, divergence_regime, "
                "sentiment_velocity_7d, is_demo FROM signal_ledger WHERE tenant_id = ? "
            )
            params: List[Any] = [self.tenant_id]
            if not include_demo:
                sql += "AND is_demo = 0 "
            sql += "ORDER BY signal_date DESC, id DESC"
            rows = conn.execute(sql, params).fetchall()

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
        try:
            with self._connection() as conn:
                cur = conn.execute(
                    "DELETE FROM signal_ledger WHERE tenant_id = ? AND is_demo = 1",
                    (self.tenant_id,),
                )
                return int(cur.rowcount or 0)
        except Exception as exc:
            raise StorageWriteError(f"SQLite clear_demo_signals failed: {exc}") from exc

    def record_trade(self, trade: Dict[str, Any]) -> None:
        try:
            executed_at = str(
                trade.get("executed_at") or datetime.datetime.now(datetime.timezone.utc).isoformat()
            )
            meta = trade.get("metadata")
            meta_json = json.dumps(meta if isinstance(meta, dict) else {})
            with self._connection() as conn:
                conn.execute(
                    """
                    INSERT INTO trade_ledger (
                        tenant_id, client_order_id, executed_at, mode, ticker, side,
                        quantity, entry_price, stop_loss, take_profit, status,
                        strategy_name, rationale, metadata_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, client_order_id) DO UPDATE SET
                        executed_at = excluded.executed_at,
                        mode = excluded.mode,
                        ticker = excluded.ticker,
                        side = excluded.side,
                        quantity = excluded.quantity,
                        entry_price = COALESCE(excluded.entry_price, trade_ledger.entry_price),
                        stop_loss = COALESCE(excluded.stop_loss, trade_ledger.stop_loss),
                        take_profit = COALESCE(excluded.take_profit, trade_ledger.take_profit),
                        status = excluded.status,
                        strategy_name = COALESCE(excluded.strategy_name, trade_ledger.strategy_name),
                        rationale = COALESCE(excluded.rationale, trade_ledger.rationale),
                        metadata_json = excluded.metadata_json
                    """,
                    (
                        self.tenant_id,
                        str(trade["client_order_id"]),
                        executed_at,
                        str(trade.get("mode") or "paper").strip().lower(),
                        str(trade["ticker"]).strip().upper(),
                        str(trade["side"]).strip().upper(),
                        float(trade["quantity"]),
                        float(trade["entry_price"]) if trade.get("entry_price") is not None else None,
                        float(trade["stop_loss"]) if trade.get("stop_loss") is not None else None,
                        float(trade["take_profit"]) if trade.get("take_profit") is not None else None,
                        str(trade.get("status") or "SUBMITTED"),
                        trade.get("strategy_name"),
                        trade.get("rationale"),
                        meta_json,
                    ),
                )
        except Exception as exc:
            raise StorageWriteError(f"SQLite record_trade failed: {exc}") from exc

    def fetch_trades(
        self,
        mode: Optional[str] = None,
        ticker: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        try:
            with self._connection() as conn:
                sql = (
                    "SELECT id, tenant_id, client_order_id, executed_at, mode, ticker, side, "
                    "quantity, entry_price, stop_loss, take_profit, status, strategy_name, "
                    "rationale, metadata_json FROM trade_ledger WHERE tenant_id = ? "
                )
                params: List[Any] = [self.tenant_id]
                if mode:
                    sql += "AND mode = ? "
                    params.append(mode.strip().lower())
                if ticker:
                    sql += "AND ticker = ? "
                    params.append(ticker.strip().upper())
                sql += "ORDER BY executed_at DESC, id DESC LIMIT ?"
                params.append(int(limit))
                rows = conn.execute(sql, params).fetchall()
        except Exception:
            return []

        results: List[Dict[str, Any]] = []
        for r in rows:
            try:
                meta = json.loads(r[14]) if r[14] else {}
            except Exception:
                meta = {}
            results.append(
                {
                    "id": r[0],
                    "tenant_id": r[1],
                    "client_order_id": r[2],
                    "executed_at": r[3],
                    "mode": r[4],
                    "ticker": r[5],
                    "side": r[6],
                    "quantity": float(r[7]),
                    "entry_price": r[8],
                    "stop_loss": r[9],
                    "take_profit": r[10],
                    "status": r[11],
                    "strategy_name": r[12],
                    "rationale": r[13],
                    "metadata": meta if isinstance(meta, dict) else {},
                }
            )
        return results


# -----------------------------------------------------------------------------
# Supabase PostgreSQL Implementation
# -----------------------------------------------------------------------------
class SupabaseStorage(StorageBackend):
    """Supabase PostgreSQL storage backend over HTTPS via official `supabase` SDK."""

    backend_name: str = "Supabase PostgreSQL"

    def __init__(self, url: str, key: str, client: Any = None, tenant_id: Optional[str] = None):
        self.url = url
        self.key = key
        self.tenant_id = get_tenant_id(tenant_id)
        self.client = client if client is not None else get_supabase_client(url, key)

    def _run_with_retry(self, fn_call, op_name: str, raise_on_error: bool = False):
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            try:
                return fn_call()
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.3)
        logger.warning("Supabase %s failed after retries: %s", op_name, last_exc)
        if raise_on_error:
            raise StorageWriteError(f"Supabase {op_name} failed after retries: {last_exc}") from last_exc
        return None

    def get_cached_sentiment(self, cache_key: str, ttl_hours: int = 6) -> Optional[Dict[str, Any]]:
        resp = self._run_with_retry(
            lambda: self.client.table("sentiment_cache")
            .select("payload, cached_at")
            .eq("tenant_id", self.tenant_id)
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
            "tenant_id": self.tenant_id,
            "cache_key": cache_key,
            "ticker": ticker.strip().upper(),
            "payload": payload,
            "cached_at": now_iso,
        }
        self._run_with_retry(
            lambda: self.client.table("sentiment_cache")
            .upsert(record, on_conflict="tenant_id,cache_key")
            .execute(),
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
        record: Dict[str, Any] = {
            "tenant_id": self.tenant_id,
            "ticker": ticker.strip().upper(),
            "snapshot_date": snapshot_date,
            "retail_sentiment": float(retail),
            "specialist_sentiment": float(specialist),
            "post_volume": int(volume),
            "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        if price is not None:
            record["price"] = float(price)
        self._run_with_retry(
            lambda: self.client.table("sentiment_snapshots")
            .upsert(record, on_conflict="tenant_id,ticker,snapshot_date")
            .execute(),
            "upsert_sentiment_snapshot",
            raise_on_error=True,
        )

    def get_sentiment_history(self, ticker: str, days: int = 30) -> List[Dict[str, Any]]:
        sym = ticker.strip().upper()
        resp = self._run_with_retry(
            lambda: self.client.table("sentiment_snapshots")
            .select("snapshot_date, ticker, price, retail_sentiment, specialist_sentiment, post_volume")
            .eq("tenant_id", self.tenant_id)
            .eq("ticker", sym)
            .order("snapshot_date", desc=True)
            .limit(int(days))
            .execute(),
            "get_sentiment_history",
        )
        rows = list(reversed(getattr(resp, "data", None) or []))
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
        payload: Dict[str, Any] = {
            "tenant_id": self.tenant_id,
            "signal_date": signal["signal_date"],
            "run_timestamp": signal["run_timestamp"],
            "ticker": str(signal["ticker"]).strip().upper(),
            "conviction_score": int(signal["conviction_score"]),
            "stance": str(signal["stance"]),
            "retail_sentiment": float(signal["retail_sentiment"]),
            "specialist_sentiment": float(signal["specialist_sentiment"]),
            "divergence_spread": float(signal["divergence_spread"]),
            "divergence_regime": str(signal["divergence_regime"]),
            "sentiment_velocity_7d": float(signal.get("sentiment_velocity_7d", 0.0)),
            "is_demo": bool(signal.get("is_demo", False)),
        }
        if signal.get("entry_price") is not None:
            payload["entry_price"] = float(signal["entry_price"])
        self._run_with_retry(
            lambda: self.client.table("signal_ledger")
            .upsert(payload, on_conflict="tenant_id,ticker,signal_date,is_demo")
            .execute(),
            "record_signal",
            raise_on_error=True,
        )

    def fetch_signals(self, include_demo: bool = False) -> List[Dict[str, Any]]:
        def _query():
            q = self.client.table("signal_ledger").select("*").eq("tenant_id", self.tenant_id)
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
            lambda: self.client.table("signal_ledger")
            .delete()
            .eq("tenant_id", self.tenant_id)
            .eq("is_demo", True)
            .execute(),
            "clear_demo_signals",
            raise_on_error=True,
        )
        rows = getattr(resp, "data", None) or []
        return len(rows)

    def record_trade(self, trade: Dict[str, Any]) -> None:
        payload: Dict[str, Any] = {
            "tenant_id": self.tenant_id,
            "client_order_id": str(trade["client_order_id"]),
            "executed_at": str(
                trade.get("executed_at") or datetime.datetime.now(datetime.timezone.utc).isoformat()
            ),
            "mode": str(trade.get("mode") or "paper").strip().lower(),
            "ticker": str(trade["ticker"]).strip().upper(),
            "side": str(trade["side"]).strip().upper(),
            "quantity": float(trade["quantity"]),
            "status": str(trade.get("status") or "SUBMITTED"),
            "metadata": trade.get("metadata") if isinstance(trade.get("metadata"), dict) else {},
        }
        for opt_float in ("entry_price", "stop_loss", "take_profit"):
            if trade.get(opt_float) is not None:
                payload[opt_float] = float(trade[opt_float])
        for opt_str in ("strategy_name", "rationale"):
            if trade.get(opt_str) is not None:
                payload[opt_str] = str(trade[opt_str])
        self._run_with_retry(
            lambda: self.client.table("trade_ledger")
            .upsert(payload, on_conflict="tenant_id,client_order_id")
            .execute(),
            "record_trade",
            raise_on_error=True,
        )

    def fetch_trades(
        self,
        mode: Optional[str] = None,
        ticker: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        def _query():
            q = self.client.table("trade_ledger").select("*").eq("tenant_id", self.tenant_id)
            if mode:
                q = q.eq("mode", mode.strip().lower())
            if ticker:
                q = q.eq("ticker", ticker.strip().upper())
            return q.order("executed_at", desc=True).order("id", desc=True).limit(int(limit)).execute()

        resp = self._run_with_retry(_query, "fetch_trades")
        rows = getattr(resp, "data", None) or []
        return [
            {
                "id": r.get("id"),
                "tenant_id": str(r.get("tenant_id") or self.tenant_id),
                "client_order_id": str(r["client_order_id"]),
                "executed_at": str(r.get("executed_at") or ""),
                "mode": str(r["mode"]),
                "ticker": str(r["ticker"]),
                "side": str(r["side"]),
                "quantity": float(r["quantity"]),
                "entry_price": r.get("entry_price"),
                "stop_loss": r.get("stop_loss"),
                "take_profit": r.get("take_profit"),
                "status": str(r.get("status") or "SUBMITTED"),
                "strategy_name": r.get("strategy_name"),
                "rationale": r.get("rationale"),
                "metadata": r.get("metadata") if isinstance(r.get("metadata"), dict) else {},
            }
            for r in rows
        ]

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
# Factory Function with 60-Second Failure Cooldown
# -----------------------------------------------------------------------------
_STORAGE_LOCK = threading.Lock()
_SUPABASE_COOLDOWN_UNTIL: float = 0.0
_DEFAULT_SQLITE_SINGLETON: Dict[str, SQLiteStorage] = {}


def _reset_storage_cache() -> None:
    """Clear cached default storage state and reset the Supabase failure cooldown."""
    global _SUPABASE_COOLDOWN_UNTIL
    with _STORAGE_LOCK:
        _SUPABASE_COOLDOWN_UNTIL = 0.0
        _DEFAULT_SQLITE_SINGLETON.clear()


def _check_supabase_reachable(url: str, key: str, tenant_id: str) -> Optional[SupabaseStorage]:
    try:
        client = get_supabase_client(url, key)
        client.table("sentiment_cache").select("cache_key").limit(1).execute()
        return SupabaseStorage(url=url, key=key, client=client, tenant_id=tenant_id)
    except Exception as exc:
        logger.warning(
            "Supabase unavailable (%s); falling back cleanly to Local SQLite for %ds.",
            exc,
            int(SUPABASE_RETRY_COOLDOWN_SECONDS),
        )
        return None


def _cached_default_storage(
    url: str,
    key: str,
    tenant_id: Optional[str] = None,
    strict_cloud: bool = False,
) -> StorageBackend:
    global _SUPABASE_COOLDOWN_UNTIL
    resolved_tenant = get_tenant_id(tenant_id)
    if url and key:
        now_mono = time.monotonic()
        with _STORAGE_LOCK:
            in_cooldown = now_mono < _SUPABASE_COOLDOWN_UNTIL
        if not in_cooldown:
            supa = _check_supabase_reachable(url, key, tenant_id=resolved_tenant)
            if supa is not None:
                with _STORAGE_LOCK:
                    _SUPABASE_COOLDOWN_UNTIL = 0.0
                return supa
            with _STORAGE_LOCK:
                _SUPABASE_COOLDOWN_UNTIL = time.monotonic() + SUPABASE_RETRY_COOLDOWN_SECONDS
        if strict_cloud:
            raise StorageUnavailableError(
                "Supabase is unreachable while strict_cloud=True; refusing silent SQLite fallback."
            )
    elif strict_cloud and url:
        raise StorageUnavailableError(
            "SUPABASE_URL is configured but Supabase API key is missing while strict_cloud=True."
        )

    with _STORAGE_LOCK:
        if resolved_tenant not in _DEFAULT_SQLITE_SINGLETON:
            _DEFAULT_SQLITE_SINGLETON[resolved_tenant] = SQLiteStorage(
                DEFAULT_DB_PATH, tenant_id=resolved_tenant
            )
        return _DEFAULT_SQLITE_SINGLETON[resolved_tenant]


_cached_default_storage.clear = _reset_storage_cache  # type: ignore[attr-defined]


def get_storage(
    db_path: Optional[Path] = None,
    tenant_id: Optional[str] = None,
    strict_cloud: bool = False,
) -> StorageBackend:
    """
    Factory returning `SupabaseStorage` when valid credentials exist and are reachable,
    else `SQLiteStorage` (with a 60s failure cooldown so Supabase recovers automatically
    after transient outages). When `strict_cloud=True` and `SUPABASE_URL` is configured,
    fails closed by raising `StorageUnavailableError` instead of falling back to SQLite.
    Explicit non-default `db_path` returns isolated `SQLiteStorage(db_path)` for unit tests.
    """
    resolved_tenant = get_tenant_id(tenant_id)
    if db_path is not None and Path(db_path).resolve() != DEFAULT_DB_PATH.resolve():
        return SQLiteStorage(Path(db_path), tenant_id=resolved_tenant)
    url, key = get_supabase_credentials()
    return _cached_default_storage(
        url, key, tenant_id=resolved_tenant, strict_cloud=strict_cloud
    )
