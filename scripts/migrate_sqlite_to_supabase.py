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
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from data.storage import DEFAULT_DB_PATH, SupabaseStorage, get_supabase_credentials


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


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def load_sqlite_export(db_path: Path) -> Dict[str, List[Dict[str, Any]]]:
    """Read and normalize all migration rows from a local SQLite database."""
    if not db_path.exists():
        return {"sentiment_cache": [], "sentiment_snapshots": [], "signal_ledger": []}

    conn = sqlite3.connect(str(db_path), timeout=15)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    cache_rows: List[Dict[str, Any]] = []
    snapshot_map: Dict[tuple[str, str], Dict[str, Any]] = {}
    signal_rows: List[Dict[str, Any]] = []

    try:
        if _table_exists(conn, "sentiment_cache"):
            for r in conn.execute("SELECT cache_key, ticker, payload_json, fetched_at FROM sentiment_cache").fetchall():
                cache_rows.append(
                    {
                        "cache_key": str(r[0]),
                        "ticker": str(r[1]).strip().upper(),
                        "payload": _parse_json_dict(r[2]),
                        "cached_at": str(r[3] or now_iso),
                    }
                )

        if _table_exists(conn, "sentiment_history"):
            for r in conn.execute(
                "SELECT date, ticker, price, retail_sentiment, specialist_sentiment, post_volume, created_at FROM sentiment_history"
            ).fetchall():
                key = (str(r[1]).strip().upper(), str(r[0]))
                snapshot_map[key] = {
                    "ticker": key[0],
                    "snapshot_date": key[1],
                    "price": r[2],
                    "retail_sentiment": float(r[3] or 0.0),
                    "specialist_sentiment": float(r[4] or 0.0),
                    "post_volume": int(r[5] or 0),
                    "updated_at": str(r[6] or now_iso),
                }

        if _table_exists(conn, "sentiment_snapshots"):
            for r in conn.execute(
                "SELECT ticker, snapshot_date, price, retail_sentiment, specialist_sentiment, post_volume, updated_at FROM sentiment_snapshots"
            ).fetchall():
                key = (str(r[0]).strip().upper(), str(r[1]))
                snapshot_map[key] = {
                    "ticker": key[0],
                    "snapshot_date": key[1],
                    "price": r[2],
                    "retail_sentiment": float(r[3] or 0.0),
                    "specialist_sentiment": float(r[4] or 0.0),
                    "post_volume": int(r[5] or 0),
                    "updated_at": str(r[6] or now_iso),
                }

        if _table_exists(conn, "signal_ledger"):
            for r in conn.execute(
                "SELECT signal_date, run_timestamp, ticker, entry_price, conviction_score, stance, "
                "retail_sentiment, specialist_sentiment, divergence_spread, divergence_regime, "
                "sentiment_velocity_7d, is_demo FROM signal_ledger"
            ).fetchall():
                signal_rows.append(
                    {
                        "signal_date": str(r[0]),
                        "run_timestamp": str(r[1] or now_iso),
                        "ticker": str(r[2]).strip().upper(),
                        "entry_price": r[3],
                        "conviction_score": int(r[4]),
                        "stance": str(r[5]),
                        "retail_sentiment": float(r[6] or 0.0),
                        "specialist_sentiment": float(r[7] or 0.0),
                        "divergence_spread": float(r[8] or 0.0),
                        "divergence_regime": str(r[9]),
                        "sentiment_velocity_7d": float(r[10] or 0.0),
                        "is_demo": bool(int(r[11] or 0)),
                    }
                )
    finally:
        conn.close()

    return {
        "sentiment_cache": cache_rows,
        "sentiment_snapshots": list(snapshot_map.values()),
        "signal_ledger": signal_rows,
    }


def migrate_sqlite_to_supabase(
    db_path: Path = DEFAULT_DB_PATH,
    supabase_storage: SupabaseStorage | None = None,
    batch_size: int = 100,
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
        "sentiment_cache", payloads["sentiment_cache"], on_conflict="cache_key", batch_size=batch_size
    )
    n_snap = supabase_storage.batch_upsert_table(
        "sentiment_snapshots", payloads["sentiment_snapshots"], on_conflict="ticker,snapshot_date", batch_size=batch_size
    )
    n_sig = supabase_storage.batch_upsert_table(
        "signal_ledger", payloads["signal_ledger"], on_conflict="ticker,signal_date,is_demo", batch_size=batch_size
    )
    return {"cache": n_cache, "snapshots": n_snap, "signals": n_sig}


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate local SQLite sentiment/backtest DB to Supabase PostgreSQL.")
    parser.add_argument("--db-path", default=str(DEFAULT_DB_PATH), help="Path to local SQLite DB file.")
    args = parser.parse_args()

    res = migrate_sqlite_to_supabase(Path(args.db_path))
    print(f"Migrated {res['cache']} cache rows, {res['snapshots']} snapshots, {res['signals']} ledger signals")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
