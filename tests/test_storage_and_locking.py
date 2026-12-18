"""
tests/test_storage_and_locking.py
Regression tests for Task 2.2:
- Unified FileLock + atomic JSON + rotating JSONL helper in tools/file_io.py
- AutoPilotConfig._extra_fields unknown-field round-trip preservation
- PaperTradingEngine locking across cancel_order / corporate actions / starting capital
- Advisory schema validation against journal/schemas/desk_v2_runtime.schema.json
- SQLite busy_timeout=15000 + WAL, unique dedup keys, portfolio_snapshots, & 7-table migrator
"""

from __future__ import annotations

import datetime
import json
from unittest.mock import MagicMock

import pytest


def test_file_io_atomic_write_and_jsonl_rotation(tmp_path):
    from tools.file_io import FileLock, append_jsonl_rotating, atomic_write_json

    target = tmp_path / "cfg.json"
    atomic_write_json(target, {"a": 1, "b": "ok"})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1, "b": "ok"}

    with pytest.raises(ValueError):
        atomic_write_json(str(tmp_path / "bad\x00.json"), {})

    lock_path = tmp_path / "test.lock"
    with FileLock(lock_path, timeout=2.0):
        assert lock_path.exists()

    log_file = tmp_path / "events.jsonl"
    for i in range(15):
        append_jsonl_rotating(log_file, {"idx": i, "pad": "x" * 100}, max_bytes=450, backup_count=2)

    assert log_file.is_file()
    assert (tmp_path / "events.jsonl.1").is_file()
    assert (tmp_path / "events.jsonl.2").is_file()
    assert not (tmp_path / "events.jsonl.3").exists()


def test_autopilot_config_preserves_unknown_extra_fields():
    from tools.auto_portfolio_manager import AutoPilotConfig

    raw = {
        "enabled": True,
        "mc_paths": 1500,
        "future_custom_flag": "keep-me",
        "custom_nested_limits": {"max_sector": 0.25},
    }
    cfg = AutoPilotConfig.from_dict(raw)
    assert cfg.enabled is True
    assert cfg.mc_paths == 1500
    dumped = cfg.to_dict()
    assert dumped["future_custom_flag"] == "keep-me"
    assert dumped["custom_nested_limits"] == {"max_sector": 0.25}
    assert "_extra_fields" not in dumped


def test_paper_engine_lifecycle_mutators_use_portfolio_lock(tmp_path, monkeypatch):
    from tools.paper_trading import PaperTradingEngine

    pf = tmp_path / "pf.json"
    pe = PaperTradingEngine(portfolio_file=str(pf), initial_capital=100_000.0, enforce_journal_gate=False)

    lock_entries = []
    orig_lock = pe._portfolio_lock

    from contextlib import contextmanager

    @contextmanager
    def _counting_lock():
        lock_entries.append(1)
        with orig_lock():
            yield

    monkeypatch.setattr(pe, "_portfolio_lock", _counting_lock)

    pe.execute_trade(
        "AAPL",
        "Equities",
        "BUY",
        10.0,
        150.0,
        order_type="limit",
        limit_price=140.0,
        queue_unfilled_limit=True,
        current_time=datetime.datetime(2026, 12, 17, 10, 30, tzinfo=datetime.timezone.utc),
    )
    before_cancel = len(lock_entries)
    ord_id = pe.load_portfolio()["open_orders"][0]["order_id"]
    ok, _ = pe.cancel_order(ord_id)
    assert ok is True
    assert len(lock_entries) > before_cancel

    before_div = len(lock_entries)
    pe.apply_short_borrow_cost(days=1)
    assert len(lock_entries) > before_div

    before_cap = len(lock_entries)
    pe.set_starting_capital(120_000.0)
    assert len(lock_entries) > before_cap


def test_desk_data_loader_advisory_schema_validation(tmp_path):
    from tools.desk_data_loader import load_portfolio_state, validate_runtime_payload

    ok, errs = validate_runtime_payload("paper_portfolio", {"initial_cash": 100.0})
    assert ok is False and len(errs) >= 1

    with pytest.raises(ValueError):
        validate_runtime_payload("paper_portfolio", {"initial_cash": 100.0}, strict=True)

    # Advisory validation never blocks reading malformed runtime files
    bad_pf = tmp_path / "paper_portfolio.json"
    bad_pf.write_text(json.dumps({"initial_cash": 50_000.0}), encoding="utf-8")
    loaded = load_portfolio_state(portfolio_file=bad_pf)
    assert loaded["_data_source"] == "local_journal"
    assert loaded["initial_cash"] == 50_000.0


def test_sqlite_pragmas_snapshots_and_7_table_migration(tmp_path):
    from data.storage import SQLiteStorage, SupabaseStorage
    from scripts.migrate_sqlite_to_supabase import load_sqlite_export, migrate_sqlite_to_supabase

    db_file = tmp_path / "meridian_full.db"
    st = SQLiteStorage(db_file)
    with st._connection() as conn:
        busy = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        j_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    assert int(busy) >= 15000
    assert j_mode == "wal"

    st.set_cached_sentiment("NVDA::default", "NVDA", {"score": 80})
    st.upsert_sentiment_snapshot("NVDA", "2026-12-17", 135.0, 12.0, 24.0, 50)
    st.record_signal({
        "signal_date": "2026-12-17",
        "run_timestamp": "2026-12-17T15:00:00+00:00",
        "ticker": "NVDA",
        "entry_price": 135.0,
        "conviction_score": 82,
        "stance": "BUY",
        "retail_sentiment": 12.0,
        "specialist_sentiment": 24.0,
        "divergence_spread": 12.0,
        "divergence_regime": "Bullish",
        "is_demo": False,
    })
    st.record_trade({
        "client_order_id": "cid-1",
        "executed_at": "2026-12-17T15:01:00+00:00",
        "mode": "paper",
        "ticker": "NVDA",
        "side": "BUY",
        "quantity": 10,
        "entry_price": 135.0,
        "status": "FILLED",
    })
    st.record_portfolio_snapshot({
        "snapshot_at": "2026-12-17T16:00:00+00:00",
        "mode": "paper",
        "equity": 101_500.0,
        "cash": 88_000.0,
        "buying_power": 88_000.0,
        "positions": [{"symbol": "NVDA", "qty": 10}],
    })
    # Duplicate snapshot_at upserts cleanly without creating 2 rows
    st.record_portfolio_snapshot({
        "snapshot_at": "2026-12-17T16:00:00+00:00",
        "mode": "paper",
        "equity": 101_600.0,
        "cash": 88_000.0,
        "buying_power": 88_000.0,
        "positions": [{"symbol": "NVDA", "qty": 10}],
    })
    snaps = st.fetch_portfolio_snapshots(mode="paper")
    assert len(snaps) == 1
    assert snaps[0]["equity"] == 101_600.0

    st.record_chart_analysis({
        "ticker": "NVDA",
        "timeframe": "15m",
        "regime": "UPTREND",
        "created_at": "2026-12-17T15:05:00+00:00",
    })
    st.record_pending_setup({
        "symbol": "NVDA",
        "timeframe": "15m",
        "strategy_id": "orb",
        "side": "BUY",
        "entry": 135.0,
        "stop_loss": 130.0,
        "take_profit": 145.0,
        "qty": 10.0,
        "created_at": "2026-12-17T15:06:00+00:00",
    })

    exported = load_sqlite_export(db_file)
    for tbl in (
        "sentiment_cache",
        "sentiment_snapshots",
        "signal_ledger",
        "trade_ledger",
        "portfolio_snapshots",
        "chart_analyses",
        "pending_trade_setups",
    ):
        assert len(exported[tbl]) == 1

    mock_client = MagicMock()
    mock_tbl = MagicMock()
    mock_client.table.return_value = mock_tbl
    mock_tbl.upsert.return_value = mock_tbl
    mock_tbl.execute.return_value = MagicMock(data=[])
    supa = SupabaseStorage(url="https://demo.supabase.co", key="service_role_key", client=mock_client)

    summary = migrate_sqlite_to_supabase(db_path=db_file, supabase_storage=supa, batch_size=100)
    assert summary == {
        "cache": 1,
        "snapshots": 1,
        "signals": 1,
        "trades": 1,
        "portfolio_snapshots": 1,
        "chart_analyses": 1,
        "pending_trade_setups": 1,
    }


def test_ledger_production_env_requires_hmac_key(tmp_path, monkeypatch):
    import tools.ledger as ledger_mod

    monkeypatch.setenv("ENV", "production")
    monkeypatch.delenv("LEDGER_HMAC_KEY", raising=False)
    monkeypatch.delenv("LEDGER_HMAC_STRICT", raising=False)
    key_path = tmp_path / "prod_key.sec"
    monkeypatch.setattr(ledger_mod, "KEY_FILE_PATH", str(key_path))

    with pytest.raises(ValueError, match="LEDGER_HMAC_KEY"):
        ledger_mod.get_hmac_key()

    assert not key_path.exists()
