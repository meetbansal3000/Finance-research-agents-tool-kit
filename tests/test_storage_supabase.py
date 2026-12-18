from __future__ import annotations

import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from data.signal_ledger import clear_demo_signals, fetch_signals, record_signal
from data.storage import SQLiteStorage, StorageWriteError, SupabaseStorage, get_storage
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
    assert mock_tbl.upsert.call_args.kwargs["on_conflict"] == "tenant_id,cache_key"

    supa.upsert_sentiment_snapshot("NVDA", "2026-11-28", 150.0, 10.0, 35.0, 25)
    assert mock_tbl.upsert.call_args.kwargs["on_conflict"] == "tenant_id,ticker,snapshot_date"

    # None price must be omitted from upsert payload so stored prices are not overwritten with NULL
    supa.upsert_sentiment_snapshot("NVDA", "2026-11-29", None, 12.0, 40.0, 18)
    upserted_snap = mock_tbl.upsert.call_args.args[0]
    assert "price" not in upserted_snap
    assert upserted_snap["tenant_id"] == "default"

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
    assert mock_tbl.upsert.call_args.kwargs["on_conflict"] == "tenant_id,ticker,signal_date,is_demo"

    supa.record_signal(
        {
            "signal_date": "2026-11-29",
            "run_timestamp": now_iso,
            "ticker": "NVDA",
            "entry_price": None,
            "conviction_score": 75,
            "stance": "Accumulate / Watchlist",
            "retail_sentiment": 5.0,
            "specialist_sentiment": 25.0,
            "divergence_spread": 20.0,
            "divergence_regime": "Smart-Money Accumulation",
            "sentiment_velocity_7d": 3.0,
            "is_demo": False,
        }
    )
    upserted_sig = mock_tbl.upsert.call_args.args[0]
    assert "entry_price" not in upserted_sig

    supa.record_trade(
        {
            "client_order_id": "ord-123",
            "mode": "paper",
            "ticker": "NVDA",
            "side": "BUY",
            "quantity": 10,
            "entry_price": 150.0,
        }
    )
    assert mock_tbl.upsert.call_args.kwargs["on_conflict"] == "tenant_id,client_order_id"

    # Simulate temporary network error on execute() -> reads return cleanly, critical writes raise StorageWriteError
    mock_tbl.execute.side_effect = RuntimeError("temporary network blip")
    assert supa.fetch_signals(include_demo=True) == []
    with pytest.raises(StorageWriteError):
        supa.upsert_sentiment_snapshot("NVDA", "2026-11-30", 151.0, 10.0, 30.0, 15)
    with pytest.raises(StorageWriteError):
        supa.record_signal(
            {
                "signal_date": "2026-11-30",
                "run_timestamp": now_iso,
                "ticker": "NVDA",
                "conviction_score": 80,
                "stance": "High-Conviction Buy",
                "retail_sentiment": 10.0,
                "specialist_sentiment": 30.0,
                "divergence_spread": 20.0,
                "divergence_regime": "Neutral",
            }
        )
    with pytest.raises(StorageWriteError):
        supa.record_trade({"client_order_id": "ord-fail", "ticker": "NVDA", "side": "BUY", "quantity": 1})
    with pytest.raises(StorageWriteError):
        supa.clear_demo_signals()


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


def test_get_sentiment_history_returns_newest_30_days_ascending(tmp_path):
    db_file = tmp_path / "history_45.db"
    st_eng = SQLiteStorage(db_file)
    base_date = datetime.date(2026, 1, 1)
    all_dates = [(base_date + datetime.timedelta(days=i)).isoformat() for i in range(45)]

    for idx, d_str in enumerate(all_dates):
        st_eng.upsert_sentiment_snapshot("NVDA", d_str, 100.0 + idx, float(idx), float(idx + 5), idx + 1)

    hist = st_eng.get_sentiment_history("NVDA", days=30)
    assert len(hist) == 30
    assert [row["date"] for row in hist] == all_dates[-30:]
    assert hist[0]["date"] == all_dates[15]
    assert hist[-1]["date"] == all_dates[-1]

    # Verify SupabaseStorage reverses DESC-ordered rows back to ascending order
    mock_client = MagicMock()
    mock_tbl = MagicMock()
    mock_client.table.return_value = mock_tbl
    for method in ("select", "eq", "order", "limit"):
        getattr(mock_tbl, method).return_value = mock_tbl
    desc_rows = [
        {
            "snapshot_date": d_str,
            "ticker": "NVDA",
            "price": 100.0 + idx,
            "retail_sentiment": float(idx),
            "specialist_sentiment": float(idx + 5),
            "post_volume": idx + 1,
        }
        for idx, d_str in reversed(list(enumerate(all_dates[-30:], start=15)))
    ]
    mock_tbl.execute.return_value = MagicMock(data=desc_rows)
    supa = SupabaseStorage(url="https://demo.supabase.co", key="service_role_key", client=mock_client)
    supa_hist = supa.get_sentiment_history("NVDA", days=30)
    assert mock_tbl.order.call_args.kwargs["desc"] is True
    assert [row["date"] for row in supa_hist] == all_dates[-30:]


def test_sqlite_trade_ledger_and_tenant_isolation(tmp_path):
    db_file = tmp_path / "trades.db"
    t1 = SQLiteStorage(db_file, tenant_id="tenant_a")
    t2 = SQLiteStorage(db_file, tenant_id="tenant_b")

    t1.record_trade(
        {
            "client_order_id": "ord-1",
            "mode": "paper",
            "ticker": "AAPL",
            "side": "BUY",
            "quantity": 5,
            "entry_price": 220.0,
            "metadata": {"source": "test"},
        }
    )
    assert len(t1.fetch_trades()) == 1
    assert t1.fetch_trades()[0]["ticker"] == "AAPL"
    assert t2.fetch_trades() == []


def test_storage_cooldown_recovers_after_transient_outage(monkeypatch):
    from data import storage as storage_mod

    storage_mod._reset_storage_cache()
    monkeypatch.setenv("SUPABASE_URL", "https://demo.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service_role_key")

    clock = [1000.0]
    monkeypatch.setattr(storage_mod.time, "monotonic", lambda: clock[0])

    calls = {"count": 0}
    supa_instance = MagicMock(spec=SupabaseStorage)

    def fake_probe(url, key, tenant_id):
        calls["count"] += 1
        return None if calls["count"] == 1 else supa_instance

    monkeypatch.setattr(storage_mod, "_check_supabase_reachable", fake_probe)

    # First call fails -> falls back to SQLite and enters 60s cooldown
    eng1 = get_storage()
    assert isinstance(eng1, SQLiteStorage)
    assert calls["count"] == 1

    # Within 60s cooldown -> does not re-probe Supabase
    clock[0] = 1030.0
    eng2 = get_storage()
    assert isinstance(eng2, SQLiteStorage)
    assert calls["count"] == 1

    # After 60s cooldown -> re-probes and recovers SupabaseStorage
    clock[0] = 1061.0
    eng3 = get_storage()
    assert eng3 is supa_instance
    assert calls["count"] == 2
    storage_mod._reset_storage_cache()


def test_supabase_storage_positions_and_upsert_conflicts():
    mock_client = MagicMock()
    mock_tbl = MagicMock()
    mock_client.table.return_value = mock_tbl
    for method in ("select", "eq", "order", "limit", "upsert"):
        getattr(mock_tbl, method).return_value = mock_tbl
    mock_tbl.execute.return_value = MagicMock(
        data=[
            {
                "id": 1,
                "tenant_id": "default",
                "snapshot_at": "2026-12-17T16:00:00+00:00",
                "mode": "paper",
                "equity": 100_000.0,
                "cash": 90_000.0,
                "buying_power": 90_000.0,
                "positions": [{"symbol": "NVDA", "qty": 10}],
            }
        ]
    )

    supa = SupabaseStorage(url="https://demo.supabase.co", key="service_role_key", client=mock_client)

    supa.record_portfolio_snapshot(
        {
            "snapshot_at": "2026-12-17T16:00:00+00:00",
            "mode": "paper",
            "equity": 100_000.0,
            "cash": 90_000.0,
            "positions": [{"symbol": "NVDA", "qty": 10}],
        }
    )
    snap_payload = mock_tbl.upsert.call_args.args[0]
    assert "positions" in snap_payload
    assert "positions_json" not in snap_payload
    assert snap_payload["positions"] == [{"symbol": "NVDA", "qty": 10}]
    assert mock_tbl.upsert.call_args.kwargs["on_conflict"] == "tenant_id,mode,snapshot_at"

    fetched_snaps = supa.fetch_portfolio_snapshots(mode="paper")
    assert len(fetched_snaps) == 1
    assert fetched_snaps[0]["positions"] == [{"symbol": "NVDA", "qty": 10}]

    supa.record_chart_analysis(
        {
            "ticker": "NVDA",
            "timeframe": "15m",
            "regime": "UPTREND",
            "created_at": "2026-12-17T15:05:00+00:00",
        }
    )
    mock_tbl.insert.assert_not_called()
    assert mock_tbl.upsert.call_args.kwargs["on_conflict"] == "tenant_id,ticker,timeframe,created_at"

    supa.record_pending_setup(
        {
            "symbol": "NVDA",
            "timeframe": "15m",
            "strategy_id": "orb",
            "side": "BUY",
            "entry": 135.0,
            "stop_loss": 130.0,
            "take_profit": 145.0,
            "qty": 10.0,
            "created_at": "2026-12-17T15:06:00+00:00",
        }
    )
    mock_tbl.insert.assert_not_called()
    assert mock_tbl.upsert.call_args.kwargs["on_conflict"] == "tenant_id,symbol,timeframe,strategy_id,created_at"
