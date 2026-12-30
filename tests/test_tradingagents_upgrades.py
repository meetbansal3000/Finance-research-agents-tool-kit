"""
tests/test_tradingagents_upgrades.py - Comprehensive offline unit tests for the
TradingAgents v1.0.4-inspired Meridian runtime upgrades:
  - Slice 1: TurnScope single-flight dedup, failure eviction, shared semaphore,
             and bounded agent runtime (caps, shared TurnBudget, wrap-up, elision).
  - Slice 2: Zero-copy ProvenanceLedger payload store & resolve_ledger_refs.
  - Slice 3: Automated DecisionSettler (T+5/T+20 vs SPY, single-source guard,
             immature/gap/unsettleable, PIT lesson filtering).
  - Slice 4: run_research.py --plan / --json NDJSON stream & PolymarketProvider.
"""

from __future__ import annotations

import concurrent.futures
import datetime
import json
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agents.fixed_income_macro_agent import FixedIncomeMacroAgent
from agents.runtime import (
    AGENT_REPORT,
    DATA_NOT_INSTRUCTIONS,
    AgentCaps,
    AgentEvent,
    EventEmitter,
    TurnBudget,
    elide_context_window,
    run_bounded_agent,
)
from connectors.mcp_server import dispatch_tool
from run_research import build_research_plan, run_pipeline
from terminal.providers.polymarket_provider import PolymarketProvider, SOURCE_TAG
from tools.data_layer import DataLayer
from tools.decision_settlement import DecisionSettler, load_pit_lessons
from tools.journal import DecisionJournal
from tools.ledger import ProvenanceLedger, compute_entry_hash, resolve_ledger_refs
from tools.turn_scope import TurnCancelledError, TurnScope, once_per_turn


# ---------------------------------------------------------------------------
# Slice 1: TurnScope & Bounded Agent Runtime
# ---------------------------------------------------------------------------

def test_turn_scope_single_flight_dedup_10_threads() -> None:
    calls = 0
    calls_lock = threading.Lock()
    barrier = threading.Barrier(10)

    def loader() -> dict:
        nonlocal calls
        time.sleep(0.05)
        with calls_lock:
            calls += 1
        return {"ticker": "AAPL", "price": 212.5}

    with TurnScope(turn_id="t_dedup", max_concurrent_data_calls=4) as scope:
        def worker(_idx: int) -> dict:
            barrier.wait()
            return once_per_turn("quote:AAPL", loader)

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            results = list(ex.map(scope.bind(worker), range(10)))

        stats = scope.stats()

    assert calls == 1
    assert len(results) == 10
    assert all(r == {"ticker": "AAPL", "price": 212.5} for r in results)
    assert stats["upstream_calls"] == 1
    assert stats["deduped_hits"] == 9
    assert stats["evicted_failures"] == 0


def test_turn_scope_evicts_exceptions_and_keep_if_failures() -> None:
    attempts = 0

    def flaky() -> dict:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient 503")
        if attempts == 2:
            return {"status": "data_unavailable"}
        return {"status": "ok", "value": 42}

    with TurnScope(turn_id="t_evict") as scope:
        with pytest.raises(RuntimeError, match="transient 503"):
            once_per_turn("k", flaky)
        r2 = once_per_turn("k", flaky, keep_if=lambda r: r.get("status") == "ok")
        assert r2 == {"status": "data_unavailable"}
        r3 = once_per_turn("k", flaky, keep_if=lambda r: r.get("status") == "ok")
        assert r3 == {"status": "ok", "value": 42}
        # Now cached
        r4 = once_per_turn("k", flaky, keep_if=lambda r: r.get("status") == "ok")
        assert r4 == {"status": "ok", "value": 42}
        stats = scope.stats()

    assert attempts == 3
    assert stats["evicted_failures"] == 2
    assert stats["deduped_hits"] == 1


def test_turn_scope_semaphore_bound_and_cancel() -> None:
    active = 0
    max_active = 0
    lock = threading.Lock()

    def slow_work(i: int) -> int:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return i

    with TurnScope(turn_id="t_sem", max_concurrent_data_calls=2) as scope:
        def run_key(i: int) -> int:
            return once_per_turn(f"key_{i}", lambda: slow_work(i))

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            out = list(ex.map(scope.bind(run_key), range(6)))

        assert sorted(out) == list(range(6))
        assert max_active <= 2

        scope.cancel()
        with pytest.raises(TurnCancelledError):
            once_per_turn("after_cancel", lambda: 1)


def test_turn_scope_passthrough_outside_scope() -> None:
    count = 0

    def fn() -> int:
        nonlocal count
        count += 1
        return count

    assert once_per_turn("same_key", fn) == 1
    assert once_per_turn("same_key", fn) == 2


def test_data_layer_get_quote_dedups_inside_turn_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dl = DataLayer()
    dl.cache.cache_dir = str(tmp_path)
    calls = 0

    def fake_impl(ticker: str, ledger=None, force_refresh: bool = False) -> dict:
        nonlocal calls
        time.sleep(0.03)
        calls += 1
        return {"ticker": ticker, "price": 195.0, "source": "mock", "cached": False}

    monkeypatch.setattr(dl, "_get_quote_impl", fake_impl)
    with TurnScope(turn_id="dl_test") as scope:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(scope.bind(lambda _: dl.get_quote("NVDA")), range(6)))

    assert calls == 1
    assert all(r["price"] == 195.0 for r in results)


def test_elide_context_window_preserves_user_and_ledger_id() -> None:
    msgs = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "Analyze AAPL"},
        {"role": "tool", "ledger_id": "LEDGER_0007", "content": "[LEDGER_0007] " + ("X" * 1000)},
        {"role": "assistant", "content": "recent thought"},
        {"role": "user", "content": "final follow-up"},
    ]
    elided = elide_context_window(msgs, max_chars=400, keep_recent=2, preview_chars=40)
    assert elided[0]["content"] == "SYS"
    assert elided[1]["content"] == "Analyze AAPL"
    assert "LEDGER_0007" in elided[2]["content"]
    assert "call inspect_ledger to re-read" in elided[2]["content"]
    assert elided[2].get("elided") is True
    assert elided[-1]["content"] == "final follow-up"


def test_run_bounded_agent_step_cap_triggers_tool_less_wrap_up() -> None:
    calls: list[dict] = []

    def model_fn(messages, *, tool_choice, hurried_mode, step):
        calls.append({
            "system": messages[0]["content"],
            "tool_choice": tool_choice,
            "hurried_mode": hurried_mode,
            "step": step,
        })
        if hurried_mode:
            return {"content": "Wrapped up summary with gaps.", "tokens": 50}
        return {
            "content": "Calling tool",
            "tool_calls": [{"id": f"c{step}", "name": "ping", "arguments": {"n": step}}],
            "tokens": 100,
        }

    ledger = ProvenanceLedger(run_id="rt_step_cap")
    result = run_bounded_agent(
        system_prompt="You are a test analyst.",
        user_prompt="Check AAPL",
        model_fn=model_fn,
        tools={"ping": lambda n: {"pong": n}},
        caps=AgentCaps(max_steps=2, max_run_tokens=10_000, max_turn_tokens=10_000, wall_time_s=60.0),
        ledger=ledger,
    )

    assert result.status == "capped"
    assert result.cap_reason == "max_steps"
    assert result.steps_executed == 2
    assert result.answer == "Wrapped up summary with gaps."
    assert calls[-1]["tool_choice"] == "none"
    assert calls[-1]["hurried_mode"] is True
    assert DATA_NOT_INSTRUCTIONS in calls[0]["system"]
    assert AGENT_REPORT in calls[0]["system"]
    event_types = [e.event_type for e in result.events]
    assert "agent.started" in event_types
    assert "cap.reached" in event_types
    assert "agent.completed" in event_types


def test_run_bounded_agent_shared_turn_budget_and_wall_time_reserve() -> None:
    budget = TurnBudget(max_turn_tokens=120)

    def tok_model(messages, *, tool_choice, hurried_mode, step):
        if hurried_mode:
            return {"content": "turn capped wrap", "tokens": 10}
        return {"content": "work", "tool_calls": [{"id": "1", "name": "ok", "arguments": {}}], "tokens": 130}

    r1 = run_bounded_agent(
        system_prompt="Sub 1",
        user_prompt="Q1",
        model_fn=tok_model,
        tools={"ok": lambda: {"v": 1}},
        caps=AgentCaps(max_steps=5, max_run_tokens=10_000, max_turn_tokens=120),
        turn_budget=budget,
        run_id="sub_1",
    )
    assert r1.status == "capped"
    assert r1.cap_reason == "max_turn_tokens"

    # Simulated clock triggers wall_time reserve immediately on first check (start=0.0, check=8.5 >= 10.0-2.0)
    ticks = iter([0.0, 8.5, 9.0, 9.0])

    def wall_model(messages, *, tool_choice, hurried_mode, step):
        assert hurried_mode is True
        assert tool_choice == "none"
        return {"content": "wall reserve wrap", "tokens": 5}

    r2 = run_bounded_agent(
        system_prompt="Sub 2",
        user_prompt="Q2",
        model_fn=wall_model,
        caps=AgentCaps(max_steps=5, wall_time_s=10.0, wrap_up_reserve_s=2.0),
        clock=lambda: next(ticks, 9.5),
    )
    assert r2.status == "capped"
    assert r2.cap_reason == "wall_time"
    assert r2.answer == "wall reserve wrap"


# ---------------------------------------------------------------------------
# Slice 2: Zero-Copy ProvenanceLedger Reference Bus
# ---------------------------------------------------------------------------

def test_ledger_ref_resolution_paths_and_hmac_unchanged() -> None:
    ledger = ProvenanceLedger(run_id="ref_bus_test")
    lid = ledger.record(
        tool="bars",
        inputs={"symbol": "NVDA"},
        output="bars summary",
        raw_value="bars summary",
        source="mock",
        payload={"closes": [100, 101, 102, 103, 104], "periods": [{"revenue": 500}, {"revenue": 600}]},
        step=1,
    )
    assert lid == "LEDGER_0001"
    assert ledger.verify_entry_integrity(lid) is True

    # Confirm compute_entry_hash payload format is unchanged
    entry = ledger.get_entry(lid)
    assert entry is not None
    expected = compute_entry_hash(
        ledger_id=entry["ledger_id"],
        tool=entry["tool"],
        inputs=entry["inputs"],
        raw_value=entry["raw_value"],
        source=entry["source"],
        timestamp=entry["timestamp"],
        currency=entry.get("currency"),
        unit=entry.get("unit"),
        period_end=entry.get("period_end"),
        fiscal_year=entry.get("fiscal_year"),
        run_id=entry.get("run_id"),
        accession=entry.get("accession"),
        url=entry.get("url"),
        notes=entry.get("notes"),
        source_tag=entry.get("source_tag"),
        form=entry.get("form"),
    )
    assert entry["integrity_hash"] == expected

    # Dot fields, negative index, slices, and whole payload
    resolved, refs, errs = resolve_ledger_refs(
        {
            "last": {"ref": lid, "path": "closes[-1]"},
            "tail": {"ref": lid, "path": "closes[-3:]"},
            "rev": {"ref": lid, "path": "periods[1].revenue"},
            "whole": {"ref": lid},
        },
        ledger,
        current_step=2,
    )
    assert errs == []
    assert refs == [lid]
    assert resolved["last"] == 104
    assert resolved["tail"] == [102, 103, 104]
    assert resolved["rev"] == 600
    assert resolved["whole"]["closes"] == [100, 101, 102, 103, 104]

    # Same-step forward reference rejected
    _r, _refs, same_step_errs = resolve_ledger_refs({"x": {"ref": lid, "path": "closes[-1]"}}, ledger, current_step=1)
    assert any("Same-step forward reference" in e for e in same_step_errs)

    # Actionable error hints for missing key & malformed path
    _r, _refs, bad_key_errs = resolve_ledger_refs({"x": {"ref": lid, "path": "missing_col"}}, ledger, current_step=2)
    assert any("Available keys" in e for e in bad_key_errs)

    _r, _refs, bad_path_errs = resolve_ledger_refs({"x": {"ref": lid, "path": "bad..path!"}}, ledger, current_step=2)
    assert any("Malformed path" in e for e in bad_path_errs)


def test_mcp_dispatch_tool_resolves_ledger_refs() -> None:
    ledger = ProvenanceLedger(run_id="mcp_ref_test")
    lid = ledger.record(
        tool="quote",
        inputs={"symbol": "AAPL"},
        output=200.0,
        raw_value=200.0,
        source="mock",
        payload={"spot": 200.0, "iv": 0.30},
        step=1,
    )
    out = dispatch_tool(
        "calculate_options_greeks",
        {
            "spot": {"ref": lid, "path": "spot"},
            "strike": 205.0,
            "dte": 30,
            "iv": {"ref": lid, "path": "iv"},
        },
        ledger=ledger,
        current_step=2,
    )
    assert out["spot"] == 200.0
    assert out["iv"] == 0.30
    assert out["fair_value"] > 0


# ---------------------------------------------------------------------------
# Slice 3: DecisionSettler & PIT Lesson Memory
# ---------------------------------------------------------------------------

def _mock_close_map(dates: list[str], values: list[float]) -> dict[str, float]:
    return dict(zip(dates, values))


def test_decision_settler_t5_t20_alpha_single_source_and_pit_filter(tmp_path: Path) -> None:
    dates = [f"2026-01-{d:02d}" for d in range(2, 26)]
    aapl = _mock_close_map(dates, [100.0 + i for i in range(len(dates))])
    spy = _mock_close_map(dates, [500.0 + i for i in range(len(dates))])
    lessons_file = str(tmp_path / "lessons.jsonl")

    def provider(symbol: str, start: str, end: str):
        if symbol == "AAPL":
            return "yfinance", aapl
        if symbol == "SPY":
            return "yfinance", spy
        if symbol == "MIX":
            return "finnhub", aapl
        if symbol == "GAP":
            g = dict(aapl)
            g.pop(dates[5], None)
            return "yfinance", g
        return "yfinance", {}

    settler = DecisionSettler(
        price_provider=provider,
        sessions=(5, 20),
        benchmark="SPY",
        lessons_path=lessons_file,
        grace_sessions=2,
    )

    # T+5 settled strictly entering on first close AFTER 2026-01-01 (i.e. 2026-01-02)
    r5 = settler.settle_decision(
        decision_id="DEC_0001",
        ticker="AAPL",
        decided_at="2026-01-01",
        direction="LONG",
        horizon_sessions=5,
        as_of_date="2026-01-25",
        context={"thesis": "Strong services margin"},
    )
    assert r5.status == "settled"
    assert r5.entry_date == "2026-01-02"
    assert r5.exit_date == dates[5]
    assert r5.raw_return == pytest.approx(5.0 / 100.0, abs=1e-6)
    assert r5.benchmark_return == pytest.approx(5.0 / 500.0, abs=1e-6)
    assert r5.alpha == pytest.approx(0.05 - 0.01, abs=1e-6)

    # T+20 also settles
    r20 = settler.settle_decision(
        decision_id="DEC_0001",
        ticker="AAPL",
        decided_at="2026-01-01",
        direction="LONG",
        horizon_sessions=20,
        as_of_date="2026-01-25",
    )
    assert r20.status == "settled"
    assert r20.exit_date == dates[20]

    # Immature before T+5 completes
    r_imm = settler.settle_decision(
        decision_id="DEC_0002",
        ticker="AAPL",
        decided_at="2026-01-01",
        direction="LONG",
        horizon_sessions=5,
        as_of_date="2026-01-04",
    )
    assert r_imm.status == "immature"

    # Gap when exit session missing within grace window
    r_gap = settler.settle_decision(
        decision_id="DEC_0003",
        ticker="GAP",
        decided_at="2026-01-01",
        direction="LONG",
        horizon_sessions=5,
        as_of_date=dates[5],
    )
    assert r_gap.status == "gap"

    # Unsettleable when provider mismatch violates single-source guard
    r_mix = settler.settle_decision(
        decision_id="DEC_0004",
        ticker="MIX",
        decided_at="2026-01-01",
        direction="LONG",
        horizon_sessions=5,
        as_of_date="2026-01-25",
    )
    assert r_mix.status == "unsettleable"
    assert "Single-source violation" in (r_mix.reason or "")

    # Strict PIT lesson filtering: before T+20 resolves, ONLY T+5 lesson visible
    pit_early = load_pit_lessons(dates[10], lessons_path=lessons_file)
    pit_late = load_pit_lessons(dates[22], lessons_path=lessons_file)
    assert [x["horizon_sessions"] for x in pit_early] == [5]
    assert [x["horizon_sessions"] for x in pit_late] == [5, 20]


def test_decision_settler_journal_and_pit_db(tmp_path: Path) -> None:
    journal = DecisionJournal(journal_dir=str(tmp_path / "journal"))
    journal.log_decision(
        ticker="MSFT",
        action="BUY",
        entry_price=400.0,
        target_price=460.0,
        stop_loss=370.0,
        thesis="Azure growth",
        risks="CapEx drag",
        date="2026-02-01",
    )
    assert len(journal.list_open_decisions()) == 1

    db_path = tmp_path / "pit.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE pit_research_signals (id INTEGER PRIMARY KEY, ticker TEXT, conviction_score REAL, as_of_utc TEXT, summary TEXT)"
    )
    conn.execute(
        "INSERT INTO pit_research_signals (ticker, conviction_score, as_of_utc, summary) VALUES (?, ?, ?, ?)",
        ("MSFT", -0.6, "2026-02-01T12:00:00Z", "Valuation stretched"),
    )
    conn.commit()
    conn.close()

    dates = [f"2026-02-{d:02d}" for d in range(2, 10)]
    settler = DecisionSettler(
        price_provider=lambda sym, s, e: ("yfinance", _mock_close_map(dates, [100 + i for i in range(len(dates))])),
        sessions=(5,),
        benchmark="SPY",
        lessons_path=str(tmp_path / "lessons.jsonl"),
    )
    j_res = settler.settle_journal(journal=journal, as_of_date="2026-02-10")
    p_res = settler.settle_pit_signals(db_path=db_path, as_of_date="2026-02-10")
    assert len(j_res) == 1 and j_res[0].status == "settled"
    assert len(p_res) == 1 and p_res[0].status == "settled" and p_res[0].direction == "SHORT"


# ---------------------------------------------------------------------------
# Slice 4: Plan Mode, NDJSON Event Stream & Polymarket Provider
# ---------------------------------------------------------------------------

def test_run_research_plan_mode_dry_run_and_json_ndjson() -> None:
    plan = build_research_plan("AAPL", workflow_number=2, enable_nvidia=False)
    assert plan["mode"] == "plan"
    assert plan["network_calls_made"] == 0
    assert plan["llm_calls_made"] == 0
    assert len(plan["stages"]) == 4

    proc = subprocess.run(
        [sys.executable, "run_research.py", "AAPL", "1", "--plan", "--json"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert len(lines) == 1
    parsed = AgentEvent.model_validate_json(lines[0])
    assert parsed.event_type == "plan.updated"
    assert parsed.payload["ticker"] == "AAPL"
    assert parsed.payload["network_calls_made"] == 0


def test_run_pipeline_emits_events_with_mocked_agents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeAnalyst:
        def __init__(self, ledger):
            self.ledger = ledger

        def run_workflow(self, ticker, workflow_number, enable_ai, enable_rag):
            self.ledger.record(tool="fake", inputs={"t": ticker}, output=100, source="mock")
            return {
                "markdown_report": "# Fake Analyst\n",
                "ledger": self.ledger,
                "skeptic_inputs": {},
                "kb_chunks_used": 0,
                "ai_model": "mock",
                "ai_generated": False,
            }

    class FakeVerifier:
        def __init__(self, report_path, ledger_path, perform_refetch):
            pass

        def audit(self):
            return {
                "summary": {
                    "status": "PASS",
                    "total_confirmed": 1,
                    "total_wrong": 0,
                    "total_unverifiable": 0,
                    "tagged_memory_claims": 0,
                },
                "wrong": [],
                "unverifiable": [],
                "reconciliations": [],
            }

    class FakeSkeptic:
        def __init__(self, ledger):
            self.ledger = ledger

        def evaluate_thesis(self, **kwargs):
            return {"markdown_report": "# Fake Skeptic\n", "ledger": self.ledger, "verdict": "CAUTIOUS"}

    import run_research

    monkeypatch.setattr(run_research, "AnalystAgent", FakeAnalyst)
    monkeypatch.setattr(run_research, "ReportVerifier", FakeVerifier)
    monkeypatch.setattr(run_research, "SkepticAgent", FakeSkeptic)

    emitter = EventEmitter(run_id="pipe_ev_test")
    res = run_pipeline(
        ticker="AAPL",
        workflow_number=1,
        output_dir=str(tmp_path),
        perform_refetch=False,
        event_emitter=emitter,
        quiet=True,
    )
    assert res["status"] == "COMPLETE"
    types = [e.event_type for e in emitter.events]
    assert types == ["agent.started", "ledger.recorded", "agent.completed"]


def test_polymarket_provider_filtering_cache_and_provenance() -> None:
    http_calls = 0
    future_end = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=30)).isoformat()
    past_end = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=5)).isoformat()

    def fake_http(url: str, timeout_s: float) -> dict:
        nonlocal http_calls
        http_calls += 1
        return {
            "events": [
                {
                    "slug": "fed-rates",
                    "markets": [
                        {
                            "question": "Will Fed cut rates by 25bps?",
                            "outcomes": json.dumps(["Yes", "No"]),
                            "outcomePrices": json.dumps(["0.62", "0.38"]),
                            "volumeNum": 250000,
                            "liquidityNum": 50000,
                            "endDate": future_end,
                            "closed": False,
                            "active": True,
                        },
                        {
                            "question": "Low liquidity market",
                            "outcomes": json.dumps(["Yes", "No"]),
                            "outcomePrices": json.dumps(["0.5", "0.5"]),
                            "liquidityNum": 100,
                            "endDate": future_end,
                            "closed": False,
                        },
                        {
                            "question": "Closed market",
                            "outcomes": json.dumps(["Yes", "No"]),
                            "outcomePrices": json.dumps(["1", "0"]),
                            "liquidityNum": 90000,
                            "endDate": past_end,
                            "closed": True,
                        },
                        {
                            "question": "Malformed probs",
                            "outcomes": json.dumps(["Yes", "No"]),
                            "outcomePrices": json.dumps(["1.5", "-0.5"]),
                            "liquidityNum": 90000,
                            "endDate": future_end,
                            "closed": False,
                        },
                    ],
                }
            ]
        }

    ledger = ProvenanceLedger(run_id="pm_test")
    pm = PolymarketProvider(ttl_seconds=300, http_get_json=fake_http)

    res1 = pm.search_markets("Fed rate cut", min_liquidity=1000.0, ledger=ledger)
    assert res1["status"] == "ok"
    assert res1["source_tag"] == SOURCE_TAG
    assert len(res1["markets"]) == 1
    assert res1["markets"][0]["implied_probability"] == pytest.approx(0.62)
    assert res1["dropped_malformed"] == 1
    assert res1["cached"] is False
    assert res1["ledger_id"] is not None
    assert ledger.get_entry(res1["ledger_id"])["source_tag"] == "POLYMARKET_PUBLIC"

    # Second call hits TTL cache
    res2 = pm.search_markets("Fed rate cut", min_liquidity=1000.0, ledger=ledger)
    assert res2["cached"] is True
    assert http_calls == 1

    # Macro agent advisory helper
    macro = FixedIncomeMacroAgent(ledger=ledger)
    adv = macro.fetch_macro_catalyst_odds("Fed rate cut", provider=pm)
    assert adv["advisory_only"] is True
    assert adv["overrides_risk_gates"] is False
    assert len(adv["markets"]) == 1
