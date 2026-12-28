"""
tests/test_desk_v2_config_and_loader.py
Offline unit tests for Milestone 1:
- Desk V2 config schema, calibrated defaults, validation, and atomic persistence
- Read-safe data loader with empty-state fallbacks when journal/ is missing
- Corrupt JSON/JSONL resilience and SQLiteStorage trade_ledger integration
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from data.storage import SQLiteStorage
from tools.desk_config import (
    DEFAULT_DESK_V2_CONFIG_PATH,
    DeskV2Config,
    load_desk_v2_config,
    save_desk_v2_config,
    validate_desk_v2_config,
)
from tools.desk_data_loader import (
    load_auto_pilot_snapshot,
    load_blocked_trades_log,
    load_desk_v2_dashboard_bundle,
    load_drift_summaries,
    load_portfolio_state,
    load_promotion_scorecard,
    load_shadow_trades,
    load_trade_ledger_records,
)


def test_repo_desk_v2_config_has_calibrated_defaults():
    assert DEFAULT_DESK_V2_CONFIG_PATH.is_file()
    cfg = load_desk_v2_config(strict=True)

    assert cfg.trading_mode == "paper"
    assert cfg.live_trading_enabled is False

    # Required feature flags
    assert cfg.enable_tca_v2 is True
    assert cfg.enable_vol_targeted_sizing is True
    assert cfg.enable_sector_beta_caps is True
    assert cfg.enable_shadow_mode is True

    # Required risk defaults
    assert cfg.risk_per_trade_nav_pct == pytest.approx(0.0035)
    assert cfg.max_single_position_pct == pytest.approx(0.08)
    assert cfg.max_sector_gross_pct == pytest.approx(0.25)
    assert cfg.max_net_beta_exposure == pytest.approx(0.35)
    assert cfg.min_short_price_usd == pytest.approx(10.0)
    assert cfg.max_vol_participation_pct == pytest.approx(0.02)
    assert cfg.eod_entry_cutoff_et == "15:25"
    assert set(cfg.sleeves.keys()) >= {
        "ChartEngine",
        "day-trader-skill ORB",
        "Meridian Auto-Pilot",
        "Manual",
    }


def test_desk_v2_config_validation_and_shadow_toggle(tmp_path):
    # Invalid EOD cutoff rejected
    with pytest.raises(ValueError, match="eod_entry_cutoff_et"):
        DeskV2Config(eod_entry_cutoff_et="25:99")

    # Out-of-bounds risk rejected
    with pytest.raises(ValueError):
        DeskV2Config(risk_per_trade_nav_pct=0.25)

    # Paper safety clamp enforced in validate_desk_v2_config
    clamped = validate_desk_v2_config({"trading_mode": "live", "live_trading_enabled": True})
    assert clamped.trading_mode == "paper"
    assert clamped.live_trading_enabled is False

    # Missing/corrupt config falls back cleanly when strict=False
    missing_cfg = load_desk_v2_config(tmp_path / "does_not_exist.json")
    assert isinstance(missing_cfg, DeskV2Config)

    corrupt_path = tmp_path / "corrupt.json"
    corrupt_path.write_text("{bad json", encoding="utf-8")
    fallback_cfg = load_desk_v2_config(corrupt_path)
    assert fallback_cfg.risk_per_trade_nav_pct == pytest.approx(0.0035)

    # Save & reload with shadow sleeve toggle
    custom_cfg = DeskV2Config()
    custom_cfg.sleeves["ChartEngine"].mode = "shadow"
    saved_path = save_desk_v2_config(custom_cfg, tmp_path / "desk_v2_config.json")
    reloaded = load_desk_v2_config(saved_path, strict=True)
    assert reloaded.is_sleeve_shadow("ChartEngine") is True
    assert reloaded.is_sleeve_shadow("Meridian Auto-Pilot") is False
    reloaded.enable_shadow_mode = False
    assert reloaded.is_sleeve_shadow("ChartEngine") is False


def test_data_loader_empty_journal_fallback_non_mutating(tmp_path):
    missing_journal = tmp_path / "nonexistent_journal"
    db_file = tmp_path / "empty_test.db"
    storage = SQLiteStorage(db_path=db_file, tenant_id="t_empty")

    bundle = load_desk_v2_dashboard_bundle(journal_dir=missing_journal, storage=storage)
    assert not missing_journal.exists()  # Strictly non-mutating on read
    assert bundle["has_runtime_data"] is False
    assert bundle["portfolio"]["_data_source"] == "empty_fallback"
    assert bundle["portfolio"]["positions"] == []
    assert bundle["portfolio"]["closed_trades"] == []
    assert bundle["ledger_trades"] == []
    assert bundle["drift_summaries"] == []
    assert bundle["blocked_trades"] == []
    assert bundle["shadow_trades"] == []
    assert bundle["scorecard"]["available"] is False
    assert bundle["scorecard"]["status"] == "NOT_EVALUATED"
    assert bundle["auto_pilot"]["daemon_status"]["running"] is False


def test_data_loader_populated_journal_and_corrupt_tolerance(tmp_path):
    j_dir = tmp_path / "journal"
    j_dir.mkdir(parents=True)
    drift_dir = j_dir / "drift_summaries"
    drift_dir.mkdir()

    (j_dir / "paper_portfolio.json").write_text(
        json.dumps(
            {
                "initial_cash": 100000.0,
                "cash_balance": 85000.0,
                "total_equity": 102500.0,
                "positions": [{"position_id": "POS_0001", "symbol": "NVDA", "quantity": 100.0}],
                "closed_trades": [{"position_id": "POS_0000", "symbol": "AAPL", "realized_pnl": 500.0}],
            }
        ),
        encoding="utf-8",
    )
    (j_dir / "fast_daemon_status.json").write_text(
        json.dumps({"running": True, "pid": 12345, "ticks": 42}),
        encoding="utf-8",
    )
    (j_dir / "auto_pilot_log.jsonl").write_text(
        '{"mode": "FAST_TICK", "ticks": 1}\n{corrupt_json_line\n{"mode": "SLOW_SCAN", "ticks": 2}\n',
        encoding="utf-8",
    )
    (drift_dir / "2026-12-15.json").write_text(
        json.dumps({"session_date": "2026-12-15", "paired_count": 3, "mean_slippage_bps": 1.4}),
        encoding="utf-8",
    )
    (j_dir / "blocked_trades.jsonl").write_text(
        json.dumps({"symbol": "AMD", "rejection_reason": "SECTOR_CAP_EXCEEDED"}) + "\n",
        encoding="utf-8",
    )
    (j_dir / "shadow_trades.jsonl").write_text(
        json.dumps({"symbol": "TSLA", "signal_source": "ChartEngine", "mode": "shadow"}) + "\n",
        encoding="utf-8",
    )
    (j_dir / "promotion_scorecard.json").write_text(
        json.dumps({"available": True, "status": "IN_PROGRESS", "trading_days_completed": 5}),
        encoding="utf-8",
    )

    storage = SQLiteStorage(db_path=tmp_path / "pop.db", tenant_id="t_pop")
    storage.record_trade(
        {
            "client_order_id": "fg-test-001",
            "mode": "paper",
            "ticker": "NVDA",
            "side": "BUY",
            "quantity": 100.0,
            "entry_price": 150.0,
            "status": "FILLED",
        }
    )

    bundle = load_desk_v2_dashboard_bundle(journal_dir=j_dir, storage=storage)
    assert bundle["has_runtime_data"] is True
    assert bundle["portfolio"]["_data_source"] == "local_journal"
    assert len(bundle["portfolio"]["positions"]) == 1
    assert len(bundle["ledger_trades"]) == 1
    assert bundle["auto_pilot"]["daemon_status"]["pid"] == 12345
    assert len(bundle["auto_pilot"]["recent_logs"]) == 2  # Skipped corrupt line cleanly
    assert bundle["auto_pilot"]["recent_logs"][0]["mode"] == "SLOW_SCAN"
    assert len(bundle["drift_summaries"]) == 1
    assert bundle["blocked_trades"][0]["rejection_reason"] == "SECTOR_CAP_EXCEEDED"
    assert bundle["shadow_trades"][0]["signal_source"] == "ChartEngine"
    assert bundle["scorecard"]["trading_days_completed"] == 5

    # Corrupt portfolio JSON falls back cleanly to empty state
    (j_dir / "paper_portfolio.json").write_text("{broken", encoding="utf-8")
    pf_fallback = load_portfolio_state(journal_dir=j_dir)
    assert pf_fallback["_data_source"] == "empty_fallback"
    assert load_auto_pilot_snapshot(journal_dir=Path(tmp_path / "none"))["has_state_file"] is False
    assert load_drift_summaries(journal_dir=Path(tmp_path / "none")) == []
    assert load_blocked_trades_log(journal_dir=Path(tmp_path / "none")) == []
    assert load_shadow_trades(journal_dir=Path(tmp_path / "none")) == []
    assert load_promotion_scorecard(journal_dir=Path(tmp_path / "none"))["available"] is False
    assert len(load_trade_ledger_records(mode="paper", storage=storage)) == 1


def test_desk_v2_config_mtime_cache_and_invalidation(tmp_path, monkeypatch):
    cfg_path = tmp_path / "cached_desk_v2_config.json"
    save_desk_v2_config(DeskV2Config(max_single_position_pct=0.07), cfg_path)

    parse_calls = [0]
    real_load = json.load

    def _counting_load(fh, *args, **kwargs):
        parse_calls[0] += 1
        return real_load(fh, *args, **kwargs)

    monkeypatch.setattr("tools.desk_config.json.load", _counting_load)

    first = load_desk_v2_config(cfg_path, strict=True)
    second = load_desk_v2_config(cfg_path, strict=True)
    assert first.max_single_position_pct == pytest.approx(0.07)
    assert second.max_single_position_pct == pytest.approx(0.07)
    assert parse_calls[0] == 1

    # In-place mutation must not poison the cache
    first.enable_shadow_mode = False
    third = load_desk_v2_config(cfg_path, strict=True)
    assert third.enable_shadow_mode is True
    assert parse_calls[0] == 1

    # save_desk_v2_config invalidates cached entry immediately
    save_desk_v2_config(DeskV2Config(max_single_position_pct=0.09), cfg_path)
    fourth = load_desk_v2_config(cfg_path, strict=True)
    assert fourth.max_single_position_pct == pytest.approx(0.09)
    assert parse_calls[0] == 2
