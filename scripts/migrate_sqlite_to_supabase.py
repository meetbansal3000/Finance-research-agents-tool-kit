#!/usr/bin/env python3
"""
scripts/migrate_sqlite_to_supabase.py - One-Time Idempotent SQLite -> Supabase Migrator
Reads existing rows from local `data/sentiment_cache.db` (`sentiment_cache`,
`sentiment_snapshots` / legacy `sentiment_history`, and `signal_ledger`), normalizes types,
and upserts into Supabase PostgreSQL in batches of 100 rows.

Usage:
    python scripts/migrate_sqlite_to_supabase.py [--db-path data/sentiment_cache.db]
"""

from __future__ import annotations

import argparse
import datetime
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from data.storage import DEFAULT_DB_PATH, SupabaseStorage, get_supabase_credentials, get_tenant_id


def _parse_json_dict(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"raw": raw}
        except Exception:
            return {"raw": raw}
    return {}


def _parse_json_val(raw: Any, default: Any) -> Any:
    if isinstance(raw, type(default)):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, type(default)) else default
        except Exception:
            return default
    return default


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def load_sqlite_export(db_path: Path, tenant_id: str | None = None) -> Dict[str, List[Dict[str, Any]]]:
    """Read and normalize all migration rows from a local SQLite database (7 tables)."""
    resolved_tenant = get_tenant_id(tenant_id)
    empty_payload: Dict[str, List[Dict[str, Any]]] = {
        "sentiment_cache": [],
        "sentiment_snapshots": [],
        "signal_ledger": [],
        "trade_ledger": [],
        "portfolio_snapshots": [],
        "chart_analyses": [],
        "pending_trade_setups": [],
    }
    if not db_path.exists():
        return empty_payload

    conn = sqlite3.connect(str(db_path), timeout=15)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    cache_rows: List[Dict[str, Any]] = []
    snapshot_map: Dict[tuple[str, str], Dict[str, Any]] = {}
    signal_rows: List[Dict[str, Any]] = []
    trade_rows: List[Dict[str, Any]] = []
    portfolio_rows: List[Dict[str, Any]] = []
    chart_rows: List[Dict[str, Any]] = []
    setup_rows: List[Dict[str, Any]] = []

    try:
        if _table_exists(conn, "sentiment_cache"):
            cols = {row[1] for row in conn.execute("PRAGMA table_info(sentiment_cache)").fetchall()}
            sql = (
                "SELECT tenant_id, cache_key, ticker, payload_json, fetched_at FROM sentiment_cache"
                if "tenant_id" in cols
                else "SELECT 'default', cache_key, ticker, payload_json, fetched_at FROM sentiment_cache"
            )
            for r in conn.execute(sql).fetchall():
                cache_rows.append(
                    {
                        "tenant_id": str(r[0] or resolved_tenant),
                        "cache_key": str(r[1]),
                        "ticker": str(r[2]).strip().upper(),
                        "payload": _parse_json_dict(r[3]),
                        "cached_at": str(r[4] or now_iso),
                    }
                )

        if _table_exists(conn, "sentiment_history"):
            for r in conn.execute(
                "SELECT date, ticker, price, retail_sentiment, specialist_sentiment, post_volume, created_at FROM sentiment_history"
            ).fetchall():
                key = (str(r[1]).strip().upper(), str(r[0]))
                snapshot_map[key] = {
                    "tenant_id": resolved_tenant,
                    "ticker": key[0],
                    "snapshot_date": key[1],
                    "price": r[2],
                    "retail_sentiment": float(r[3] or 0.0),
                    "specialist_sentiment": float(r[4] or 0.0),
                    "post_volume": int(r[5] or 0),
                    "updated_at": str(r[6] or now_iso),
                }

        if _table_exists(conn, "sentiment_snapshots"):
            cols = {row[1] for row in conn.execute("PRAGMA table_info(sentiment_snapshots)").fetchall()}
            sql = (
                "SELECT tenant_id, ticker, snapshot_date, price, retail_sentiment, specialist_sentiment, post_volume, updated_at FROM sentiment_snapshots"
                if "tenant_id" in cols
                else "SELECT 'default', ticker, snapshot_date, price, retail_sentiment, specialist_sentiment, post_volume, updated_at FROM sentiment_snapshots"
            )
            for r in conn.execute(sql).fetchall():
                key = (str(r[1]).strip().upper(), str(r[2]))
                snapshot_map[key] = {
                    "tenant_id": str(r[0] or resolved_tenant),
                    "ticker": key[0],
                    "snapshot_date": key[1],
                    "price": r[3],
                    "retail_sentiment": float(r[4] or 0.0),
                    "specialist_sentiment": float(r[5] or 0.0),
                    "post_volume": int(r[6] or 0),
                    "updated_at": str(r[7] or now_iso),
                }

        if _table_exists(conn, "signal_ledger"):
            cols = {row[1] for row in conn.execute("PRAGMA table_info(signal_ledger)").fetchall()}
            sql = (
                "SELECT tenant_id, signal_date, run_timestamp, ticker, entry_price, conviction_score, stance, "
                "retail_sentiment, specialist_sentiment, divergence_spread, divergence_regime, "
                "sentiment_velocity_7d, is_demo FROM signal_ledger"
                if "tenant_id" in cols
                else "SELECT 'default', signal_date, run_timestamp, ticker, entry_price, conviction_score, stance, "
                "retail_sentiment, specialist_sentiment, divergence_spread, divergence_regime, "
                "sentiment_velocity_7d, is_demo FROM signal_ledger"
            )
            for r in conn.execute(sql).fetchall():
                signal_rows.append(
                    {
                        "tenant_id": str(r[0] or resolved_tenant),
                        "signal_date": str(r[1]),
                        "run_timestamp": str(r[2] or now_iso),
                        "ticker": str(r[3]).strip().upper(),
                        "entry_price": r[4],
                        "conviction_score": int(r[5]),
                        "stance": str(r[6]),
                        "retail_sentiment": float(r[7] or 0.0),
                        "specialist_sentiment": float(r[8] or 0.0),
                        "divergence_spread": float(r[9] or 0.0),
                        "divergence_regime": str(r[10]),
                        "sentiment_velocity_7d": float(r[11] or 0.0),
                        "is_demo": bool(int(r[12] or 0)),
                    }
                )

        if _table_exists(conn, "trade_ledger"):
            for r in conn.execute(
                "SELECT tenant_id, client_order_id, executed_at, mode, ticker, side, quantity, "
                "entry_price, stop_loss, take_profit, status, strategy_name, rationale, metadata_json "
                "FROM trade_ledger"
            ).fetchall():
                trade_rows.append(
                    {
                        "tenant_id": str(r[0] or resolved_tenant),
                        "client_order_id": str(r[1]),
                        "executed_at": str(r[2] or now_iso),
                        "mode": str(r[3] or "paper").strip().lower(),
                        "ticker": str(r[4]).strip().upper(),
                        "side": str(r[5]).strip().upper(),
                        "quantity": float(r[6]),
                        "entry_price": r[7],
                        "stop_loss": r[8],
                        "take_profit": r[9],
                        "status": str(r[10] or "SUBMITTED"),
                        "strategy_name": r[11],
                        "rationale": r[12],
                        "metadata": _parse_json_dict(r[13]),
                    }
                )

        if _table_exists(conn, "portfolio_snapshots"):
            for r in conn.execute(
                "SELECT tenant_id, snapshot_at, mode, equity, cash, buying_power, positions_json "
                "FROM portfolio_snapshots"
            ).fetchall():
                portfolio_rows.append(
                    {
                        "tenant_id": str(r[0] or resolved_tenant),
                        "snapshot_at": str(r[1] or now_iso),
                        "mode": str(r[2] or "paper").strip().lower(),
                        "equity": float(r[3]),
                        "cash": float(r[4]),
                        "buying_power": r[5],
                        "positions_json": _parse_json_val(r[6], []),
                    }
                )

        if _table_exists(conn, "chart_analyses"):
            for r in conn.execute(
                "SELECT tenant_id, ticker, timeframe, lookback, regime, patterns_json, sr_zones_json, "
                "forecast_json, vision_review_json, provider_used, strategy_selected, created_at, "
                "realized_price_horizon, direction_hit FROM chart_analyses"
            ).fetchall():
                chart_rows.append(
                    {
                        "tenant_id": str(r[0] or resolved_tenant),
                        "ticker": str(r[1]).strip().upper(),
                        "timeframe": str(r[2]),
                        "lookback": str(r[3] or "3mo"),
                        "regime": str(r[4]),
                        "patterns_json": _parse_json_val(r[5], []),
                        "sr_zones_json": _parse_json_dict(r[6]),
                        "forecast_json": _parse_json_dict(r[7]),
                        "vision_review_json": _parse_json_dict(r[8]),
                        "provider_used": r[9],
                        "strategy_selected": r[10],
                        "created_at": str(r[11] or now_iso),
                        "realized_price_horizon": r[12],
                        "direction_hit": None if r[13] is None else bool(int(r[13])),
                    }
                )

        if _table_exists(conn, "pending_trade_setups"):
            for r in conn.execute(
                "SELECT tenant_id, symbol, timeframe, strategy_id, side, entry, stop_loss, "
                "take_profit, qty, status, client_order_id, created_at, decided_at "
                "FROM pending_trade_setups"
            ).fetchall():
                setup_rows.append(
                    {
                        "tenant_id": str(r[0] or resolved_tenant),
                        "symbol": str(r[1]).strip().upper(),
                        "timeframe": str(r[2]),
                        "strategy_id": str(r[3]),
                        "side": str(r[4]).strip().upper(),
                        "entry": float(r[5]),
                        "stop_loss": float(r[6]),
                        "take_profit": float(r[7]),
                        "qty": float(r[8]),
                        "status": str(r[9] or "PENDING_APPROVAL"),
                        "client_order_id": r[10],
                        "created_at": str(r[11] or now_iso),
                        "decided_at": r[12],
                    }
                )
    finally:
        conn.close()

    return {
        "sentiment_cache": cache_rows,
        "sentiment_snapshots": list(snapshot_map.values()),
        "signal_ledger": signal_rows,
        "trade_ledger": trade_rows,
        "portfolio_snapshots": portfolio_rows,
        "chart_analyses": chart_rows,
        "pending_trade_setups": setup_rows,
    }


def migrate_sqlite_to_supabase(
    db_path: Path = DEFAULT_DB_PATH,
    supabase_storage: SupabaseStorage | None = None,
    batch_size: int = 100,
    include_all_tables: bool = False,
) -> Dict[str, int]:
    """Read local SQLite tables and idempotently upsert batches of 100 into Supabase."""
    payloads = load_sqlite_export(Path(db_path))

    if supabase_storage is None:
        url, key = get_supabase_credentials()
        if not url or not key:
            raise RuntimeError(
                "Missing SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY (or SUPABASE_KEY) in environment."
            )
        supabase_storage = SupabaseStorage(url=url, key=key)

    n_cache = supabase_storage.batch_upsert_table(
        "sentiment_cache",
        payloads["sentiment_cache"],
        on_conflict="tenant_id,cache_key",
        batch_size=batch_size,
    )
    n_snap = supabase_storage.batch_upsert_table(
        "sentiment_snapshots",
        payloads["sentiment_snapshots"],
        on_conflict="tenant_id,ticker,snapshot_date",
        batch_size=batch_size,
    )
    n_sig = supabase_storage.batch_upsert_table(
        "signal_ledger",
        payloads["signal_ledger"],
        on_conflict="tenant_id,ticker,signal_date,is_demo",
        batch_size=batch_size,
    )
    n_trades = supabase_storage.batch_upsert_table(
        "trade_ledger",
        payloads["trade_ledger"],
        on_conflict="tenant_id,client_order_id",
        batch_size=batch_size,
    )
    n_pf_snaps = supabase_storage.batch_upsert_table(
        "portfolio_snapshots",
        payloads["portfolio_snapshots"],
        on_conflict="tenant_id,mode,snapshot_at",
        batch_size=batch_size,
    )
    n_charts = supabase_storage.batch_upsert_table(
        "chart_analyses",
        payloads["chart_analyses"],
        on_conflict="tenant_id,ticker,timeframe,created_at",
        batch_size=batch_size,
    )
    n_setups = supabase_storage.batch_upsert_table(
        "pending_trade_setups",
        payloads["pending_trade_setups"],
        on_conflict="tenant_id,symbol,timeframe,strategy_id,created_at",
        batch_size=batch_size,
    )
    result: Dict[str, int] = {"cache": n_cache, "snapshots": n_snap, "signals": n_sig}
    if include_all_tables or any((n_trades, n_pf_snaps, n_charts, n_setups)):
        result.update({
            "trades": n_trades,
            "portfolio_snapshots": n_pf_snaps,
            "chart_analyses": n_charts,
            "pending_trade_setups": n_setups,
        })
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate local SQLite sentiment/backtest DB to Supabase PostgreSQL.")
    parser.add_argument("--db-path", default=str(DEFAULT_DB_PATH), help="Path to local SQLite DB file.")
    args = parser.parse_args()

    res = migrate_sqlite_to_supabase(Path(args.db_path))
    print(f"Migrated {res['cache']} cache rows, {res['snapshots']} snapshots, {res['signals']} ledger signals")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
