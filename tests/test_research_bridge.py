"""Offline tests for ResearchSignal schema, PIT SQLite immutability, SHA-256 hashing, and offline fallback."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest
from pydantic import ValidationError

from terminal.providers.base import ResearchSignal
from terminal.research_bridge import ResearchBridge, compute_signal_hash, verify_signal_hash


def test_research_signal_schema_conviction_bounds():
    valid_min = ResearchSignal(ticker="AAPL", conviction_score=-1.0)
    valid_max = ResearchSignal(ticker="AAPL", conviction_score=1.0)
    assert valid_min.conviction_score == -1.0
    assert valid_max.conviction_score == 1.0

    with pytest.raises(ValidationError):
        ResearchSignal(ticker="AAPL", conviction_score=1.01)

    with pytest.raises(ValidationError):
        ResearchSignal(ticker="AAPL", conviction_score=-1.01)


def test_research_bridge_pit_sqlite_immutable_hash_and_wal(tmp_path):
    db_file = tmp_path / "pit_signals.db"
    bridge = ResearchBridge(db_path=db_file)

    sec_ctx_1 = {
        "revenue_growth_pct": 18.5,
        "operating_margin_pct": 28.0,
        "net_margin_pct": 22.0,
        "filings": [{"form": "10-K", "filing_date": "2026-02-01", "description": "Annual report"}],
    }
    news_ctx_1 = {
        "news": [
            {"headline": "AAPL beats revenue expectations and raises guidance"},
            {"headline": "Strong demand drives record revenue expansion"},
        ],
        "eps_surprises": [{"surprisePercent": 5.2}, {"surprisePercent": 3.1}],
        "recommendations": [{"strongBuy": 20, "buy": 10, "hold": 5, "sell": 1, "strongSell": 0}],
    }

    sec_ctx_2 = {
        "revenue_growth_pct": -18.0,
        "operating_margin_pct": -12.0,
        "filings": [
            {
                "form": "10-Q",
                "filing_date": "2026-05-01",
                "item_1a": "Management identified a material weakness and going concern risk.",
            }
        ],
    }

    sig1 = asyncio.run(
        bridge.run_research("aapl", offline=True, sec_context=sec_ctx_1, news_context=news_ctx_1)
    )
    sig2 = asyncio.run(
        bridge.run_research("AAPL", offline=True, sec_context=sec_ctx_2, news_context={})
    )

    assert sig1.ticker == "AAPL"
    assert -1.0 <= sig1.conviction_score <= 1.0
    assert sig1.conviction_score > 0.3
    assert sig1.risk_veto is False
    assert sig1.model_version == "deterministic-offline-v1"
    assert len(sig1.ledger_hash) == 64
    assert verify_signal_hash(sig1) is True
    assert compute_signal_hash(sig1) == sig1.ledger_hash

    assert sig2.risk_veto is True
    assert sig2.conviction_score <= -0.25
    assert len(sig2.ledger_hash) == 64
    assert verify_signal_hash(sig2) is True
    assert sig2.ledger_hash != sig1.ledger_hash

    # Verify append-only history & newest-first ordering
    latest = bridge.get_latest_signal("AAPL")
    assert latest is not None
    assert latest.ledger_hash == sig2.ledger_hash

    history = bridge.get_signal_history("AAPL", limit=10)
    assert len(history) == 2
    assert [h.ledger_hash for h in history] == [sig2.ledger_hash, sig1.ledger_hash]

    # Verify WAL mode & raw table rows directly in SQLite
    conn = sqlite3.connect(str(db_file))
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        row_count = conn.execute(
            "SELECT COUNT(*) FROM pit_research_signals WHERE ticker = 'AAPL'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert str(mode).lower() == "wal"
    assert row_count == 2

    # Tampering breaks hash verification
    tampered = sig1.model_copy(update={"conviction_score": -0.99})
    assert verify_signal_hash(tampered) is False


def test_research_bridge_offline_fallback_deterministic_and_no_live_calls(tmp_path, monkeypatch):
    # Ensure no live API keys or DeepResearcher URL are active
    monkeypatch.setenv("MERIDIAN_DEEP_RESEARCHER_URL", "")
    for env_var in ("DEEP_RESEARCHER_SERVER_URL", "NVIDIA_API_KEY", "NVIDIA_API_KEYS", "NVAPI_KEY"):
        monkeypatch.delenv(env_var, raising=False)

    db_file = tmp_path / "offline_det.db"
    bridge = ResearchBridge(db_path=db_file)

    # Even with offline=False, absence of keys/URL falls back deterministically without network calls
    sig = asyncio.run(bridge.run_research("NVDA", offline=False, sec_context=None, news_context=None))
    assert sig.ticker == "NVDA"
    assert sig.conviction_score == 0.0
    assert sig.risk_veto is False
    assert sig.model_version == "deterministic-offline-v1"
    assert "deterministic-offline-synthesizer" in sig.sources
    assert verify_signal_hash(sig) is True

    # Determinism check: identical inputs & timestamp produce identical SHA-256 hash
    fixed_ts = "2026-12-29T00:00:00+00:00"
    ctx = {"revenue_growth_pct": 12.0, "operating_margin_pct": 15.0}
    s_a = bridge._synthesize_offline("MSFT", fixed_ts, sec_context=ctx, news_context=None)
    s_b = bridge._synthesize_offline("MSFT", fixed_ts, sec_context=ctx, news_context=None)
    assert compute_signal_hash(s_a) == compute_signal_hash(s_b)

    # Empty ticker rejected
    with pytest.raises(ValueError):
        asyncio.run(bridge.run_research("   ", offline=True))


def test_research_bridge_meridian_deep_researcher_url_cold_path_and_unreachable_fallback(tmp_path, monkeypatch):
    for env_var in ("NVIDIA_API_KEY", "NVIDIA_API_KEYS", "NVAPI_KEY"):
        monkeypatch.delenv(env_var, raising=False)

    monkeypatch.setenv("MERIDIAN_DEEP_RESEARCHER_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("MERIDIAN_DEEP_RESEARCHER_TIMEOUT", "12.5")

    captured_init: dict[str, object] = {}

    class _FakeLiveDeepResearcherClient:
        def __init__(self, base_url=None, timeout=90.0):
            captured_init["base_url"] = base_url
            captured_init["timeout"] = timeout

        def check_health(self):
            return {"reachable": True, "status": "healthy"}

        def run_chat(self, query, ticker=None):
            return {
                "ok": True,
                "content": (
                    '{"conviction_score": 0.68, "risk_veto": false, '
                    '"catalyst_window": "Q4 Earnings", '
                    '"bull_case": ["Data center demand remains elevated"], '
                    '"bear_case": ["Gross margin normalization risk"], '
                    '"sources": ["nat-serve-8000"], '
                    '"summary": "Constructive cold-path brief from DeepResearcher."}'
                ),
            }

    monkeypatch.setattr("terminal.research_bridge.DeepResearcherClient", _FakeLiveDeepResearcherClient)

    db_file = tmp_path / "terminal_cache.db"
    bridge = ResearchBridge(db_path=db_file)
    sig_live = asyncio.run(
        bridge.run_research("NVDA", offline=False, sec_context={"revenue_growth_pct": 25.0}, news_context={})
    )

    assert captured_init["base_url"] == "http://127.0.0.1:8000"
    assert captured_init["timeout"] == 12.5
    assert sig_live.ticker == "NVDA"
    assert sig_live.conviction_score == 0.68
    assert sig_live.risk_veto is False
    assert sig_live.model_version == "deep-researcher-live"
    assert "deep-researcher" in sig_live.sources
    assert verify_signal_hash(sig_live) is True

    # Verify immutable PIT SQLite persistence
    latest = bridge.get_latest_signal("NVDA")
    assert latest is not None
    assert latest.ledger_hash == sig_live.ledger_hash

    # Now simulate unreachable MERIDIAN_DEEP_RESEARCHER_URL -> deterministic offline fallback
    class _UnreachableDeepResearcherClient:
        def __init__(self, base_url=None, timeout=90.0):
            captured_init["fallback_base_url"] = base_url
            captured_init["fallback_timeout"] = timeout

        def check_health(self):
            return {"reachable": False, "status": "offline"}

        def run_chat(self, query, ticker=None):  # pragma: no cover - must not be called when unreachable
            raise AssertionError("run_chat should not run when health check fails")

    monkeypatch.setenv("MERIDIAN_DEEP_RESEARCHER_URL", "http://127.0.0.1:19999")
    monkeypatch.setattr("terminal.research_bridge.DeepResearcherClient", _UnreachableDeepResearcherClient)

    bridge_unreach = ResearchBridge(db_path=db_file)
    sig_fb = asyncio.run(
        bridge_unreach.run_research("NVDA", offline=False, sec_context={"revenue_growth_pct": 25.0}, news_context={})
    )
    assert captured_init["fallback_base_url"] == "http://127.0.0.1:19999"
    assert sig_fb.model_version == "deterministic-offline-v1"
    assert verify_signal_hash(sig_fb) is True
    assert len(bridge_unreach.get_signal_history("NVDA", limit=10)) == 2
