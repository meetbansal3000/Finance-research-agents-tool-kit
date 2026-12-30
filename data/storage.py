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
    """Resolve active tenant_id from explicit argument, authenticated session user, or TENANT_ID."""
    if tenant_id is not None and str(tenant_id).strip():
        return str(tenant_id).strip()
    if HAS_STREAMLIT and os.environ.get("MERIDIAN_AUTH_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}:
        try:
            session_user = str(st.session_state.get("meridian_auth_user") or "").strip().lower()
            if session_user:
                return session_user
        except Exception:
            pass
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

    @abstractmethod
    def record_chart_analysis(self, analysis: Dict[str, Any]) -> Optional[int]:
        ...

    @abstractmethod
    def fetch_chart_analyses(
        self,
        ticker: Optional[str] = None,
        timeframe: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        ...

    @abstractmethod
    def update_chart_analysis_outcome(
        self,
        analysis_id: int,
        realized_price_horizon: float,
        direction_hit: bool,
    ) -> bool:
        ...

    @abstractmethod
    def record_pending_setup(self, setup: Dict[str, Any]) -> Optional[int]:
        ...

    @abstractmethod
    def fetch_pending_setups(
        self,
        status: Optional[str] = None,
        symbol: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        ...

    @abstractmethod
    def update_pending_setup_status(
        self,
        setup_id: int,
        status: str,
        client_order_id: Optional[str] = None,
        decided_at: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        ...

    @abstractmethod
    def record_portfolio_snapshot(self, snapshot: Dict[str, Any]) -> None:
        ...

    @abstractmethod
    def fetch_portfolio_snapshots(
        self,
        mode: Optional[str] = None,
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
            conn.execute("PRAGMA busy_timeout=15000")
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
                    positions_json TEXT NOT NULL DEFAULT '[]',
                    UNIQUE(tenant_id, mode, snapshot_at)
                )
                """
            )
            # Migrate pre-Phase-2 SQLite tables that lack tenant_id
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chart_analyses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    ticker TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    lookback TEXT NOT NULL,
                    regime TEXT NOT NULL,
                    patterns_json TEXT NOT NULL DEFAULT '[]',
                    sr_zones_json TEXT NOT NULL DEFAULT '{}',
                    forecast_json TEXT NOT NULL DEFAULT '{}',
                    vision_review_json TEXT NOT NULL DEFAULT '{}',
                    provider_used TEXT,
                    strategy_selected TEXT,
                    created_at TEXT NOT NULL,
                    realized_price_horizon REAL,
                    direction_hit INTEGER
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_trade_setups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    strategy_id TEXT NOT NULL,
                    side TEXT NOT NULL,
                    entry REAL NOT NULL,
                    stop_loss REAL NOT NULL,
                    take_profit REAL NOT NULL,
                    qty REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING_APPROVAL',
                    client_order_id TEXT,
                    created_at TEXT NOT NULL,
                    decided_at TEXT
                )
                """
            )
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
            for idx_sql in (
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_sqlite_portfolio_snapshots_tenant_key ON portfolio_snapshots (tenant_id, mode, snapshot_at)",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_sqlite_chart_analyses_tenant_key ON chart_analyses (tenant_id, ticker, timeframe, created_at)",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_sqlite_pending_setups_tenant_key ON pending_trade_setups (tenant_id, symbol, timeframe, strategy_id, created_at)",
            ):
                try:
                    conn.execute(idx_sql)
                except sqlite3.IntegrityError:
                    logger.debug("Skipping unique index %s due to pre-existing duplicate rows.", idx_sql)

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

    def record_chart_analysis(self, analysis: Dict[str, Any]) -> Optional[int]:
        try:
            created_at = str(
                analysis.get("created_at") or datetime.datetime.now(datetime.timezone.utc).isoformat()
            )
            dir_hit = analysis.get("direction_hit")
            dir_hit_int = None if dir_hit is None else (1 if bool(dir_hit) else 0)
            realized = (
                float(analysis["realized_price_horizon"])
                if analysis.get("realized_price_horizon") is not None
                else None
            )
            with self._connection() as conn:
                conn.execute(
                    """
                    INSERT INTO chart_analyses (
                        tenant_id, ticker, timeframe, lookback, regime,
                        patterns_json, sr_zones_json, forecast_json, vision_review_json,
                        provider_used, strategy_selected, created_at,
                        realized_price_horizon, direction_hit
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, ticker, timeframe, created_at) DO UPDATE SET
                        lookback = excluded.lookback,
                        regime = excluded.regime,
                        patterns_json = excluded.patterns_json,
                        sr_zones_json = excluded.sr_zones_json,
                        forecast_json = excluded.forecast_json,
                        vision_review_json = excluded.vision_review_json,
                        provider_used = excluded.provider_used,
                        strategy_selected = excluded.strategy_selected,
                        realized_price_horizon = COALESCE(excluded.realized_price_horizon, chart_analyses.realized_price_horizon),
                        direction_hit = COALESCE(excluded.direction_hit, chart_analyses.direction_hit)
                    """,
                    (
                        self.tenant_id,
                        str(analysis["ticker"]).strip().upper(),
                        str(analysis["timeframe"]).strip(),
                        str(analysis.get("lookback") or "3mo").strip(),
                        str(analysis["regime"]).strip(),
                        json.dumps(analysis.get("patterns_json") or []),
                        json.dumps(analysis.get("sr_zones_json") or {}),
                        json.dumps(analysis.get("forecast_json") or {}),
                        json.dumps(analysis.get("vision_review_json") or {}),
                        analysis.get("provider_used"),
                        analysis.get("strategy_selected"),
                        created_at,
                        realized,
                        dir_hit_int,
                    ),
                )
                row = conn.execute(
                    "SELECT id FROM chart_analyses WHERE tenant_id = ? AND ticker = ? AND timeframe = ? AND created_at = ?",
                    (self.tenant_id, str(analysis["ticker"]).strip().upper(), str(analysis["timeframe"]).strip(), created_at),
                ).fetchone()
                return int(row[0]) if row is not None else None
        except Exception as exc:
            raise StorageWriteError(f"SQLite record_chart_analysis failed: {exc}") from exc

    def fetch_chart_analyses(
        self,
        ticker: Optional[str] = None,
        timeframe: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        try:
            with self._connection() as conn:
                sql = (
                    "SELECT id, tenant_id, ticker, timeframe, lookback, regime, "
                    "patterns_json, sr_zones_json, forecast_json, vision_review_json, "
                    "provider_used, strategy_selected, created_at, "
                    "realized_price_horizon, direction_hit "
                    "FROM chart_analyses WHERE tenant_id = ? "
                )
                params: List[Any] = [self.tenant_id]
                if ticker:
                    sql += "AND ticker = ? "
                    params.append(ticker.strip().upper())
                if timeframe:
                    sql += "AND timeframe = ? "
                    params.append(timeframe.strip())
                sql += "ORDER BY created_at DESC, id DESC LIMIT ?"
                params.append(int(limit))
                rows = conn.execute(sql, params).fetchall()
        except Exception:
            return []

        results: List[Dict[str, Any]] = []
        for r in rows:
            results.append(
                {
                    "id": r[0],
                    "tenant_id": r[1],
                    "ticker": r[2],
                    "timeframe": r[3],
                    "lookback": r[4],
                    "regime": r[5],
                    "patterns_json": json.loads(r[6]) if r[6] else [],
                    "sr_zones_json": json.loads(r[7]) if r[7] else {},
                    "forecast_json": json.loads(r[8]) if r[8] else {},
                    "vision_review_json": json.loads(r[9]) if r[9] else {},
                    "provider_used": r[10],
                    "strategy_selected": r[11],
                    "created_at": r[12],
                    "realized_price_horizon": r[13],
                    "direction_hit": None if r[14] is None else bool(r[14]),
                }
            )
        return results

    def update_chart_analysis_outcome(
        self,
        analysis_id: int,
        realized_price_horizon: float,
        direction_hit: bool,
    ) -> bool:
        try:
            with self._connection() as conn:
                cur = conn.execute(
                    """
                    UPDATE chart_analyses
                    SET realized_price_horizon = ?, direction_hit = ?
                    WHERE tenant_id = ? AND id = ?
                    """,
                    (float(realized_price_horizon), 1 if bool(direction_hit) else 0, self.tenant_id, int(analysis_id)),
                )
                return cur.rowcount > 0
        except Exception as exc:
            raise StorageWriteError(f"SQLite update_chart_analysis_outcome failed: {exc}") from exc

    def record_pending_setup(self, setup: Dict[str, Any]) -> Optional[int]:
        try:
            created_at = str(
                setup.get("created_at") or datetime.datetime.now(datetime.timezone.utc).isoformat()
            )
            status = str(setup.get("status") or "PENDING_APPROVAL").strip().upper()
            with self._connection() as conn:
                sym_u = str(setup["symbol"]).strip().upper()
                tf_s = str(setup["timeframe"]).strip()
                strat_s = str(setup["strategy_id"]).strip()
                conn.execute(
                    """
                    INSERT INTO pending_trade_setups (
                        tenant_id, symbol, timeframe, strategy_id, side,
                        entry, stop_loss, take_profit, qty, status,
                        client_order_id, created_at, decided_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, symbol, timeframe, strategy_id, created_at) DO UPDATE SET
                        side = excluded.side,
                        entry = excluded.entry,
                        stop_loss = excluded.stop_loss,
                        take_profit = excluded.take_profit,
                        qty = excluded.qty,
                        status = excluded.status,
                        client_order_id = COALESCE(excluded.client_order_id, pending_trade_setups.client_order_id),
                        decided_at = COALESCE(excluded.decided_at, pending_trade_setups.decided_at)
                    """,
                    (
                        self.tenant_id,
                        sym_u,
                        tf_s,
                        strat_s,
                        str(setup["side"]).strip().upper(),
                        float(setup["entry"]),
                        float(setup["stop_loss"]),
                        float(setup["take_profit"]),
                        float(setup["qty"]),
                        status,
                        setup.get("client_order_id"),
                        created_at,
                        setup.get("decided_at"),
                    ),
                )
                row = conn.execute(
                    "SELECT id FROM pending_trade_setups WHERE tenant_id = ? AND symbol = ? AND timeframe = ? AND strategy_id = ? AND created_at = ?",
                    (self.tenant_id, sym_u, tf_s, strat_s, created_at),
                ).fetchone()
                return int(row[0]) if row is not None else None
        except Exception as exc:
            raise StorageWriteError(f"SQLite record_pending_setup failed: {exc}") from exc

    def fetch_pending_setups(
        self,
        status: Optional[str] = None,
        symbol: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        try:
            with self._connection() as conn:
                sql = (
                    "SELECT id, tenant_id, symbol, timeframe, strategy_id, side, "
                    "entry, stop_loss, take_profit, qty, status, client_order_id, "
                    "created_at, decided_at "
                    "FROM pending_trade_setups WHERE tenant_id = ? "
                )
                params: List[Any] = [self.tenant_id]
                if status:
                    sql += "AND status = ? "
                    params.append(status.strip().upper())
                if symbol:
                    sql += "AND symbol = ? "
                    params.append(symbol.strip().upper())
                sql += "ORDER BY created_at DESC, id DESC LIMIT ?"
                params.append(int(limit))
                rows = conn.execute(sql, params).fetchall()
        except Exception:
            return []

        return [
            {
                "id": r[0],
                "tenant_id": r[1],
                "symbol": r[2],
                "timeframe": r[3],
                "strategy_id": r[4],
                "side": r[5],
                "entry": float(r[6]),
                "stop_loss": float(r[7]),
                "take_profit": float(r[8]),
                "qty": float(r[9]),
                "status": r[10],
                "client_order_id": r[11],
                "created_at": r[12],
                "decided_at": r[13],
            }
            for r in rows
        ]

    def update_pending_setup_status(
        self,
        setup_id: int,
        status: str,
        client_order_id: Optional[str] = None,
        decided_at: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        try:
            ts = str(decided_at or datetime.datetime.now(datetime.timezone.utc).isoformat())
            clean_status = str(status).strip().upper()
            with self._connection() as conn:
                if client_order_id is not None:
                    conn.execute(
                        """
                        UPDATE pending_trade_setups
                        SET status = ?, client_order_id = ?, decided_at = ?
                        WHERE tenant_id = ? AND id = ?
                        """,
                        (clean_status, str(client_order_id), ts, self.tenant_id, int(setup_id)),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE pending_trade_setups
                        SET status = ?, decided_at = ?
                        WHERE tenant_id = ? AND id = ?
                        """,
                        (clean_status, ts, self.tenant_id, int(setup_id)),
                    )
                row = conn.execute(
                    "SELECT id, tenant_id, symbol, timeframe, strategy_id, side, "
                    "entry, stop_loss, take_profit, qty, status, client_order_id, "
                    "created_at, decided_at "
                    "FROM pending_trade_setups WHERE tenant_id = ? AND id = ?",
                    (self.tenant_id, int(setup_id)),
                ).fetchone()
            if not row:
                return None
            return {
                "id": row[0],
                "tenant_id": row[1],
                "symbol": row[2],
                "timeframe": row[3],
                "strategy_id": row[4],
                "side": row[5],
                "entry": float(row[6]),
                "stop_loss": float(row[7]),
                "take_profit": float(row[8]),
                "qty": float(row[9]),
                "status": row[10],
                "client_order_id": row[11],
                "created_at": row[12],
                "decided_at": row[13],
            }
        except Exception as exc:
            raise StorageWriteError(f"SQLite update_pending_setup_status failed: {exc}") from exc

    def record_portfolio_snapshot(self, snapshot: Dict[str, Any]) -> None:
        try:
            snap_at = str(
                snapshot.get("snapshot_at") or datetime.datetime.now(datetime.timezone.utc).isoformat()
            )
            mode = str(snapshot.get("mode") or "paper").strip().lower()
            positions = snapshot.get("positions")
            if positions is None:
                positions_json = str(snapshot.get("positions_json") or "[]")
            elif isinstance(positions, str):
                positions_json = positions
            else:
                positions_json = json.dumps(positions, default=str)
            with self._connection() as conn:
                conn.execute(
                    """
                    INSERT INTO portfolio_snapshots (
                        tenant_id, snapshot_at, mode, equity, cash, buying_power, positions_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, mode, snapshot_at) DO UPDATE SET
                        equity = excluded.equity,
                        cash = excluded.cash,
                        buying_power = excluded.buying_power,
                        positions_json = excluded.positions_json
                    """,
                    (
                        self.tenant_id,
                        snap_at,
                        mode,
                        float(snapshot["equity"]),
                        float(snapshot["cash"]),
                        float(snapshot["buying_power"]) if snapshot.get("buying_power") is not None else None,
                        positions_json,
                    ),
                )
        except Exception as exc:
            raise StorageWriteError(f"SQLite record_portfolio_snapshot failed: {exc}") from exc

    def fetch_portfolio_snapshots(
        self,
        mode: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        try:
            with self._connection() as conn:
                sql = (
                    "SELECT id, tenant_id, snapshot_at, mode, equity, cash, buying_power, positions_json "
                    "FROM portfolio_snapshots WHERE tenant_id = ? "
                )
                params: List[Any] = [self.tenant_id]
                if mode:
                    sql += "AND mode = ? "
                    params.append(mode.strip().lower())
                sql += "ORDER BY snapshot_at DESC, id DESC LIMIT ?"
                params.append(int(limit))
                rows = conn.execute(sql, params).fetchall()
        except Exception:
            return []
        return [
            {
                "id": r[0],
                "tenant_id": r[1],
                "snapshot_at": r[2],
                "mode": r[3],
                "equity": float(r[4]),
                "cash": float(r[5]),
                "buying_power": float(r[6]) if r[6] is not None else None,
                "positions": json.loads(r[7]) if r[7] else [],
            }
            for r in rows
        ]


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

    def record_chart_analysis(self, analysis: Dict[str, Any]) -> Optional[int]:
        payload: Dict[str, Any] = {
            "tenant_id": self.tenant_id,
            "ticker": str(analysis["ticker"]).strip().upper(),
            "timeframe": str(analysis["timeframe"]).strip(),
            "lookback": str(analysis.get("lookback") or "3mo").strip(),
            "regime": str(analysis["regime"]).strip(),
            "patterns_json": analysis.get("patterns_json") or [],
            "sr_zones_json": analysis.get("sr_zones_json") or {},
            "forecast_json": analysis.get("forecast_json") or {},
            "vision_review_json": analysis.get("vision_review_json") or {},
            "provider_used": analysis.get("provider_used"),
            "strategy_selected": analysis.get("strategy_selected"),
            "created_at": str(
                analysis.get("created_at") or datetime.datetime.now(datetime.timezone.utc).isoformat()
            ),
        }
        if analysis.get("realized_price_horizon") is not None:
            payload["realized_price_horizon"] = float(analysis["realized_price_horizon"])
        if analysis.get("direction_hit") is not None:
            payload["direction_hit"] = bool(analysis["direction_hit"])
        resp = self._run_with_retry(
            lambda: self.client.table("chart_analyses")
            .upsert(payload, on_conflict="tenant_id,ticker,timeframe,created_at")
            .execute(),
            "record_chart_analysis",
            raise_on_error=True,
        )
        rows = getattr(resp, "data", None) or []
        return int(rows[0]["id"]) if rows and rows[0].get("id") is not None else None

    def fetch_chart_analyses(
        self,
        ticker: Optional[str] = None,
        timeframe: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        def _query():
            q = self.client.table("chart_analyses").select("*").eq("tenant_id", self.tenant_id)
            if ticker:
                q = q.eq("ticker", ticker.strip().upper())
            if timeframe:
                q = q.eq("timeframe", timeframe.strip())
            return q.order("created_at", desc=True).order("id", desc=True).limit(int(limit)).execute()

        resp = self._run_with_retry(_query, "fetch_chart_analyses")
        rows = getattr(resp, "data", None) or []
        return [
            {
                "id": r.get("id"),
                "tenant_id": str(r.get("tenant_id") or self.tenant_id),
                "ticker": str(r["ticker"]),
                "timeframe": str(r["timeframe"]),
                "lookback": str(r.get("lookback") or "3mo"),
                "regime": str(r["regime"]),
                "patterns_json": r.get("patterns_json") or [],
                "sr_zones_json": r.get("sr_zones_json") or {},
                "forecast_json": r.get("forecast_json") or {},
                "vision_review_json": r.get("vision_review_json") or {},
                "provider_used": r.get("provider_used"),
                "strategy_selected": r.get("strategy_selected"),
                "created_at": str(r.get("created_at") or ""),
                "realized_price_horizon": r.get("realized_price_horizon"),
                "direction_hit": r.get("direction_hit"),
            }
            for r in rows
        ]

    def update_chart_analysis_outcome(
        self,
        analysis_id: int,
        realized_price_horizon: float,
        direction_hit: bool,
    ) -> bool:
        resp = self._run_with_retry(
            lambda: self.client.table("chart_analyses")
            .update(
                {
                    "realized_price_horizon": float(realized_price_horizon),
                    "direction_hit": bool(direction_hit),
                }
            )
            .eq("tenant_id", self.tenant_id)
            .eq("id", int(analysis_id))
            .execute(),
            "update_chart_analysis_outcome",
            raise_on_error=True,
        )
        rows = getattr(resp, "data", None) or []
        return len(rows) > 0

    def record_pending_setup(self, setup: Dict[str, Any]) -> Optional[int]:
        payload: Dict[str, Any] = {
            "tenant_id": self.tenant_id,
            "symbol": str(setup["symbol"]).strip().upper(),
            "timeframe": str(setup["timeframe"]).strip(),
            "strategy_id": str(setup["strategy_id"]).strip(),
            "side": str(setup["side"]).strip().upper(),
            "entry": float(setup["entry"]),
            "stop_loss": float(setup["stop_loss"]),
            "take_profit": float(setup["take_profit"]),
            "qty": float(setup["qty"]),
            "status": str(setup.get("status") or "PENDING_APPROVAL").strip().upper(),
            "created_at": str(
                setup.get("created_at") or datetime.datetime.now(datetime.timezone.utc).isoformat()
            ),
        }
        if setup.get("client_order_id") is not None:
            payload["client_order_id"] = str(setup["client_order_id"])
        if setup.get("decided_at") is not None:
            payload["decided_at"] = str(setup["decided_at"])
        resp = self._run_with_retry(
            lambda: self.client.table("pending_trade_setups")
            .upsert(payload, on_conflict="tenant_id,symbol,timeframe,strategy_id,created_at")
            .execute(),
            "record_pending_setup",
            raise_on_error=True,
        )
        rows = getattr(resp, "data", None) or []
        return int(rows[0]["id"]) if rows and rows[0].get("id") is not None else None

    def fetch_pending_setups(
        self,
        status: Optional[str] = None,
        symbol: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        def _query():
            q = self.client.table("pending_trade_setups").select("*").eq("tenant_id", self.tenant_id)
            if status:
                q = q.eq("status", status.strip().upper())
            if symbol:
                q = q.eq("symbol", symbol.strip().upper())
            return q.order("created_at", desc=True).order("id", desc=True).limit(int(limit)).execute()

        resp = self._run_with_retry(_query, "fetch_pending_setups")
        rows = getattr(resp, "data", None) or []
        return [
            {
                "id": r.get("id"),
                "tenant_id": str(r.get("tenant_id") or self.tenant_id),
                "symbol": str(r["symbol"]),
                "timeframe": str(r["timeframe"]),
                "strategy_id": str(r["strategy_id"]),
                "side": str(r["side"]),
                "entry": float(r["entry"]),
                "stop_loss": float(r["stop_loss"]),
                "take_profit": float(r["take_profit"]),
                "qty": float(r["qty"]),
                "status": str(r["status"]),
                "client_order_id": r.get("client_order_id"),
                "created_at": str(r.get("created_at") or ""),
                "decided_at": r.get("decided_at"),
            }
            for r in rows
        ]

    def update_pending_setup_status(
        self,
        setup_id: int,
        status: str,
        client_order_id: Optional[str] = None,
        decided_at: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        updates: Dict[str, Any] = {
            "status": str(status).strip().upper(),
            "decided_at": str(decided_at or datetime.datetime.now(datetime.timezone.utc).isoformat()),
        }
        if client_order_id is not None:
            updates["client_order_id"] = str(client_order_id)
        resp = self._run_with_retry(
            lambda: self.client.table("pending_trade_setups")
            .update(updates)
            .eq("tenant_id", self.tenant_id)
            .eq("id", int(setup_id))
            .execute(),
            "update_pending_setup_status",
            raise_on_error=True,
        )
        rows = getattr(resp, "data", None) or []
        if not rows:
            return None
        r = rows[0]
        return {
            "id": r.get("id"),
            "tenant_id": str(r.get("tenant_id") or self.tenant_id),
            "symbol": str(r["symbol"]),
            "timeframe": str(r["timeframe"]),
            "strategy_id": str(r["strategy_id"]),
            "side": str(r["side"]),
            "entry": float(r["entry"]),
            "stop_loss": float(r["stop_loss"]),
            "take_profit": float(r["take_profit"]),
            "qty": float(r["qty"]),
            "status": str(r["status"]),
            "client_order_id": r.get("client_order_id"),
            "created_at": str(r.get("created_at") or ""),
            "decided_at": r.get("decided_at"),
        }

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

    def record_portfolio_snapshot(self, snapshot: Dict[str, Any]) -> None:
        positions = snapshot.get("positions")
        if positions is None:
            raw_pj = snapshot.get("positions_json")
            positions = json.loads(raw_pj) if isinstance(raw_pj, str) else (raw_pj or [])
        payload: Dict[str, Any] = {
            "tenant_id": self.tenant_id,
            "snapshot_at": str(
                snapshot.get("snapshot_at") or datetime.datetime.now(datetime.timezone.utc).isoformat()
            ),
            "mode": str(snapshot.get("mode") or "paper").strip().lower(),
            "equity": float(snapshot["equity"]),
            "cash": float(snapshot["cash"]),
            "positions": positions,
        }
        if snapshot.get("buying_power") is not None:
            payload["buying_power"] = float(snapshot["buying_power"])
        self._run_with_retry(
            lambda: self.client.table("portfolio_snapshots")
            .upsert(payload, on_conflict="tenant_id,mode,snapshot_at")
            .execute(),
            "record_portfolio_snapshot",
            raise_on_error=True,
        )

    def fetch_portfolio_snapshots(
        self,
        mode: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        def _query():
            q = self.client.table("portfolio_snapshots").select("*").eq("tenant_id", self.tenant_id)
            if mode:
                q = q.eq("mode", mode.strip().lower())
            return q.order("snapshot_at", desc=True).order("id", desc=True).limit(int(limit)).execute()

        resp = self._run_with_retry(_query, "fetch_portfolio_snapshots")
        rows = getattr(resp, "data", None) or []
        return [
            {
                "id": r.get("id"),
                "tenant_id": str(r.get("tenant_id") or self.tenant_id),
                "snapshot_at": str(r["snapshot_at"]),
                "mode": str(r["mode"]),
                "equity": float(r["equity"]),
                "cash": float(r["cash"]),
                "buying_power": float(r["buying_power"]) if r.get("buying_power") is not None else None,
                "positions": r.get("positions") if isinstance(r.get("positions"), list) else [],
            }
            for r in rows
        ]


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
