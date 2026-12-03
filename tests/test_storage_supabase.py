from __future__ import annotations

import datetime
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from data.signal_ledger import clear_demo_signals, fetch_signals, record_signal
from data.storage import DEFAULT_DB_PATH, SQLiteStorage, SupabaseStorage, get_storage
from scripts.migrate_sqlite_to_supabase import load_sqlite_export, migrate_sqlite_to_supabase


def test_sqlite_storage_full_roundtrip(tmp_path):
    db_file = tmp_path / "roundtrip.db"
    st_eng = get_storage(db_path=db_file)
    assert isinstance(st_eng, SQLiteStorage)
    assert st_eng.backend_name == "Local SQLite"

    # 1. Cache 6h TTL hit
    st_eng.set_cached_sentiment("NVDA::default", "NVDA", {"ticker": "NVDA", "posts": []})
    hit = st_eng.get_cached_sentiment("NVDA::default", ttl_hours=6)
    assert hit is not None and hit["ticker"] == "NVDA"
    assert st_eng.get_cached_sentiment("NVDA::default", ttl_hours=0) is None

    # 2. Historical snapshot upsert + ordering
    d1 = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
    d2 = datetime.date.today().isoformat()
    st_eng.upsert_sentiment_snapshot("NVDA", d1, 140.0, -10.0, 25.0, 20)
    st_eng.upsert_sentiment_snapshot("NVDA", d2, 150.0, 5.0, 35.0, 30)
    hist = st_eng.get_sentiment_history("NVDA", days=30)
    assert len(hist) == 2
    assert hist[0]["date"] == d1 and hist[1]["date"] == d2

    # 3. Signal ledger upsert + demo clear
    record_signal(
        ticker="NVDA",
        entry_price=150.0,
        conviction_score=80,
        stance="High-Conviction Buy",
        retail_sentiment=-10.0,
        specialist_sentiment=40.0,
        is_demo=True,
        db_path=db_file,
    )
    record_signal(
        ticker="AAPL",
        entry_price=220.0,
        conviction_score=70,
        stance="Accumulate / Watchlist",
        retail_sentiment=15.0,
        specialist_sentiment=30.0,
        is_demo=False,
        db_path=db_file,
    )
    assert len(fetch_signals(include_demo=True, db_path=db_file)) == 2
    assert len(fetch_signals(include_demo=False, db_path=db_file)) == 1
    assert clear_demo_signals(db_path=db_file) == 1
    assert len(fetch_signals(include_demo=True, db_path=db_file)) == 1


def test_supabase_storage_upsert_retry_and_fallback(monkeypatch):
    # Verify automatic fallback to SQLite when Supabase credentials are absent
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)
    from data import storage as storage_mod
    storage_mod._cached_default_storage.clear() if hasattr(storage_mod._cached_default_storage, "clear") else None
    fallback_eng = get_storage()
    assert isinstance(fallback_eng, SQLiteStorage)
    assert fallback_eng.backend_name == "Local SQLite"

    # Mock Supabase client to verify upsert on_conflict keys and retry resilience
    mock_client = MagicMock()
    mock_tbl = MagicMock()
    mock_client.table.return_value = mock_tbl
    for method in ("select", "eq", "order", "limit", "upsert", "delete"):
        getattr(mock_tbl, method).return_value = mock_tbl

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    mock_tbl.execute.return_value = MagicMock(
        data=[
            {"cache_key": "NVDA::default", "payload": {"ticker": "NVDA", "ok": True}, "cached_at": now_iso}
        ]
    )

    supa = SupabaseStorage(url="https://demo.supabase.co", key="service_role_key", client=mock_client)
    assert supa.backend_name == "Supabase PostgreSQL"

    got = supa.get_cached_sentiment("NVDA::default", ttl_hours=6)
    assert got == {"ticker": "NVDA", "ok": True}

    supa.set_cached_sentiment("NVDA::default", "NVDA", {"ticker": "NVDA"})
    mock_tbl.upsert.assert_called()
    assert mock_tbl.upsert.call_args.kwargs["on_conflict"] == "cache_key"

    supa.upsert_sentiment_snapshot("NVDA", "2026-11-28", 150.0, 10.0, 35.0, 25)
    assert mock_tbl.upsert.call_args.kwargs["on_conflict"] == "ticker,snapshot_date"

    supa.record_signal(
        {
            "signal_date": "2026-11-28",
            "run_timestamp": now_iso,
            "ticker": "NVDA",
            "entry_price": 150.0,
            "conviction_score": 82,
            "stance": "High-Conviction Buy",
            "retail_sentiment": 10.0,
            "specialist_sentiment": 35.0,
            "divergence_spread": 25.0,
            "divergence_regime": "Smart-Money Accumulation",
            "sentiment_velocity_7d": 5.0,
            "is_demo": True,
        }
    )
    assert mock_tbl.upsert.call_args.kwargs["on_conflict"] == "ticker,signal_date,is_demo"

    # Simulate temporary network error on execute() -> returns cleanly without raising
    mock_tbl.execute.side_effect = RuntimeError("temporary network blip")
    assert supa.fetch_signals(include_demo=True) == []


def test_migration_script_normalizes_booleans_and_batches(tmp_path):
    db_file = tmp_path / "legacy.db"
    st_eng = SQLiteStorage(db_file)
    st_eng.set_cached_sentiment("MSFT::default", "MSFT", {"ticker": "MSFT", "posts": [1, 2]})
    st_eng.upsert_sentiment_snapshot("MSFT", "2026-11-27", 420.0, 5.0, 20.0, 15)
    record_signal(
        ticker="MSFT",
        entry_price=420.0,
        conviction_score=76,
        stance="High-Conviction Buy",
        retail_sentiment=5.0,
        specialist_sentiment=35.0,
        is_demo=1,
        db_path=db_file,
    )

    exported = load_sqlite_export(db_file)
    assert len(exported["sentiment_cache"]) == 1
    assert isinstance(exported["sentiment_cache"][0]["payload"], dict)
    assert exported["signal_ledger"][0]["is_demo"] is True

    mock_client = MagicMock()
    mock_tbl = MagicMock()
    mock_client.table.return_value = mock_tbl
    mock_tbl.upsert.return_value = mock_tbl
    mock_tbl.execute.return_value = MagicMock(data=[])
    supa = SupabaseStorage(url="https://demo.supabase.co", key="service_role_key", client=mock_client)

    summary = migrate_sqlite_to_supabase(db_path=db_file, supabase_storage=supa, batch_size=100)
    assert summary == {"cache": 1, "snapshots": 1, "signals": 1}


def test_zero_raw_sqlite3_leaks_outside_storage_and_migrator():
    root = Path(__file__).resolve().parent.parent
    checked_files = [
        root / "data" / "sentiment_ingest.py",
        root / "data" / "signal_ledger.py",
        root / "agents" / "conviction_pipeline.py",
        root / "agents" / "watchlist_screener.py",
        root / "analytics" / "backtest_engine.py",
        root / "views" / "watchlist_tab.py",
        root / "views" / "backtest_tab.py",
        root / "dashboard.py",
    ]
    for fp in checked_files:
        content = fp.read_text(encoding="utf-8")
        assert "sqlite3" not in content, f"Found raw sqlite3 reference in {fp}"
