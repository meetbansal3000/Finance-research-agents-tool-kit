"""
tests/test_agent_reach_client.py - Unit tests for AgentReachClient and AIPortfolioCommittee integration.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tools.agent_reach_client import AgentReachClient
from tools.ai_portfolio_committee import AIPortfolioCommittee
from tools.ledger import ProvenanceLedger


def test_agent_reach_missing_binary_and_failures(tmp_path):
    client = AgentReachClient(cli_bin=str(tmp_path / "missing.cmd"), cache_path=str(tmp_path / "cache.json"))
    client.cli_bin = None
    assert client.is_available() is False
    res = client.search_channel("youtube", "NVDA earnings")
    assert res["ok"] is False
    assert res["error_code"] == "NOT_INSTALLED"

    fake_bin = tmp_path / "agent-reach.cmd"
    fake_bin.write_text("@echo off\n", encoding="utf-8")
    client2 = AgentReachClient(cli_bin=str(fake_bin), cache_path=str(tmp_path / "cache2.json"), timeout=2.0)
    assert client2.is_available() is True

    with patch("tools.agent_reach_client.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="x", timeout=2.0)):
        tout = client2.search_channel("youtube", "NVDA")
    assert tout["ok"] is False
    assert tout["error_code"] == "TIMEOUT"

    rate_proc = MagicMock(
        returncode=1,
        stdout=json.dumps({"ok": False, "error": {"code": "RATE_LIMITED", "message": "slow down"}}),
        stderr="",
    )
    with patch("tools.agent_reach_client.subprocess.run", return_value=rate_proc):
        rl = client2.search_channel("reddit", "NVDA")
    assert rl["ok"] is False
    assert rl["error_code"] == "RATE_LIMITED"


def test_agent_reach_cache_and_ledger(tmp_path):
    fake_bin = tmp_path / "agent-reach.cmd"
    fake_bin.write_text("@echo off\n", encoding="utf-8")
    cache_file = tmp_path / "reach_cache.json"
    client = AgentReachClient(cli_bin=str(fake_bin), cache_path=str(cache_file), ttl_seconds=900.0)
    ledger = ProvenanceLedger(run_id="test_reach_ledger")

    ok_proc = MagicMock(
        returncode=0,
        stdout="warning line\n" + json.dumps({
            "schema_version": 1,
            "ok": True,
            "items": [
                {
                    "title": "NVDA SEC probe and lawsuit investigation update",
                    "url": "https://youtube.com/watch?v=abc123",
                    "text": "Regulatory probe and lawsuit risk weigh on guidance.",
                }
            ],
        }),
        stderr="",
    )
    with patch("tools.agent_reach_client.subprocess.run", return_value=ok_proc) as mock_run:
        first = client.fetch_ticker_due_diligence("NVDA", channels=("youtube",), ledger=ledger)
        second = client.fetch_ticker_due_diligence("NVDA", channels=("youtube",), ledger=ledger)

    assert mock_run.call_count == 1
    assert first["cached"] is False
    assert second["cached"] is True
    assert first["reach_count"] == 1
    assert first["reach_sentiment"] < 0.0
    assert "REGULATORY" in first["reach_catalysts"]
    assert "LITIGATION_RISK" in first["reach_catalysts"]
    assert len(ledger.entries) == 1
    entry = next(iter(ledger.entries.values()))
    assert entry["source_tag"] == "AGENT_REACH_CLI"
    assert entry["url"] == "https://youtube.com/watch?v=abc123"


def test_ai_committee_vetoes_on_bearish_reach_signal(tmp_path, monkeypatch):
    fake_bin = tmp_path / "agent-reach.cmd"
    fake_bin.write_text("@echo off\n", encoding="utf-8")
    client = AgentReachClient(cli_bin=str(fake_bin), cache_path=str(tmp_path / "reach_cache.json"))

    bearish_proc = MagicMock(
        returncode=0,
        stdout=json.dumps({
            "ok": True,
            "items": [
                {
                    "title": "ACME SEC fraud probe lawsuit recall and guidance cut",
                    "url": "https://youtube.com/watch?v=xyz",
                    "text": "DOJ investigation and lawsuit after earnings miss.",
                }
            ],
        }),
        stderr="",
    )
    comm = AIPortfolioCommittee(
        cache_path=str(tmp_path / "ai_cache.json"),
        ttl_seconds=300.0,
        agent_reach_client=client,
    )
    monkeypatch.setattr(comm, "_call_fast_llm_json", lambda s, u: {})

    with patch("tools.agent_reach_client.subprocess.run", return_value=bearish_proc):
        review = comm.run_llm_committee_review(
            evaluations=[
                {
                    "symbol": "ACME",
                    "side": "LONG",
                    "asset_class": "Equities",
                    "unrealized_pnl_pct": 1.0,
                    "peak_pnl_pct": 2.0,
                    "rsi14": 55.0,
                    "trend": "UPTREND",
                    "momentum_score": 68,
                    "trigger_type": "HOLD",
                }
            ],
            opportunities=[
                {
                    "ticker": "ACME",
                    "bias": "LONG",
                    "spot_price": 50.0,
                    "pop_cf_pct": 74.0,
                    "expected_pnl_usd": 2000.0,
                    "cf_var_99_pct": 2.1,
                    "rsi14": 55.0,
                    "trend": "UPTREND",
                    "momentum_score": 70,
                    "committee_verdict": "APPROVED",
                    "already_open": False,
                },
                {
                    "ticker": "CORR",
                    "bias": "LONG",
                    "spot_price": 60.0,
                    "pop_cf_pct": 74.0,
                    "expected_pnl_usd": 2000.0,
                    "cf_var_99_pct": 2.1,
                    "rsi14": 55.0,
                    "trend": "UPTREND",
                    "momentum_score": 70,
                    "committee_verdict": "APPROVED",
                    "already_open": False,
                    "news_count": 2,
                    "news_sentiment": -0.20,
                    "news_bias": "BEARISH_NEWS",
                    "news_headlines": ["CORR faces regulatory scrutiny"],
                },
            ],
            quant_summary={"var_report": {"var_99_pct": 1.5, "cvar_99_dollar": 3000.0}, "options_summary": {}},
        )

    # Secondary-only: Agent Reach alone softens to CAUTION (never unilaterally VETO or TIGHTEN_STOP)
    assert review["candidate_verdicts"]["ACME"]["verdict"] == "CAUTION"
    assert review["position_verdicts"]["ACME"]["action"] == "HOLD"
    assert "Reach=" in review["candidate_verdicts"]["ACME"]["reason"]
    # Corroborated: primary adverse news + adverse Agent Reach produces VETO
    assert review["candidate_verdicts"]["CORR"]["verdict"] == "VETO"


def test_youtube_digest_stops_on_rate_limit_and_kb_ingestion(tmp_path):
    fake_bin = tmp_path / "agent-reach.cmd"
    fake_bin.write_text("@echo off\n", encoding="utf-8")
    client = AgentReachClient(cli_bin=str(fake_bin), cache_path=str(tmp_path / "reach_cache.json"))
    ledger = ProvenanceLedger(run_id="test_yt_digest")

    search_out = MagicMock(
        returncode=0,
        stdout=json.dumps({
            "ok": True,
            "items": [
                {"title": "NVDA CEO interview AI chip growth", "url": "https://www.youtube.com/watch?v=vid00000001", "author": "CNBC", "text": "Blackwell demand strong", "raw": {"id": "vid00000001"}},
                {"title": "NVDA second clip", "url": "https://www.youtube.com/watch?v=vid00000002", "author": "Bloomberg", "text": "Margin outlook", "raw": {"id": "vid00000002"}},
            ],
        }),
        stderr="",
    )
    sub_rate_limit = MagicMock(
        returncode=1,
        stdout=json.dumps({"ok": False, "error": {"code": "RATE_LIMITED", "message": "429 Too Many Requests"}}),
        stderr="",
    )

    with patch("tools.agent_reach_client.subprocess.run", side_effect=[search_out, sub_rate_limit]) as mock_run:
        digest = client.fetch_youtube_research_digest("NVDA", max_videos=2, include_subtitles=True, ledger=ledger)

    # Search + 1 subtitle call; stops subtitle fetches immediately after RATE_LIMITED
    assert mock_run.call_count == 2
    assert digest["video_count"] == 2
    assert digest["errors"] == [{"stage": "subtitle", "url": "https://www.youtube.com/watch?v=vid00000001", "code": "RATE_LIMITED"}]
    assert len(ledger.entries) == 1

    # Now test KB training ingestion (CEO interview / trader playbook -> LocalKnowledgeBase)
    read_out = MagicMock(
        returncode=0,
        stdout=json.dumps({
            "ok": True,
            "items": [
                {
                    "title": "Institutional Order Flow Playbook",
                    "url": "https://www.youtube.com/watch?v=vid00000003",
                    "author": "ProDesk",
                    "published_at": "2026-10-01",
                    "text": "Fallback desc",
                    "raw": {"id": "vid00000003"},
                }
            ],
        }),
        stderr="",
    )
    sub_ok = MagicMock(
        returncode=0,
        stdout=json.dumps({
            "ok": True,
            "items": [{"title": "Institutional Order Flow Playbook", "url": "https://www.youtube.com/watch?v=vid00000003", "text": "Always define risk before entry and respect liquidity sweeps."}],
        }),
        stderr="",
    )
    mock_kb = MagicMock()
    mock_kb.ingest_file.return_value = 3
    transcripts_dir = tmp_path / "transcripts"

    with patch("tools.agent_reach_client.subprocess.run", side_effect=[read_out, sub_ok]):
        res = client.ingest_youtube_to_knowledge_base(
            "https://www.youtube.com/watch?v=vid00000003",
            ticker="GENERAL",
            category="trader_playbook",
            kb=mock_kb,
            transcripts_dir=str(transcripts_dir),
        )

    assert res["ok"] is True
    assert res["chunks_added"] == 3
    assert res["ingested"][0]["source_kind"] == "subtitle_transcript"
    saved_file = res["ingested"][0]["filepath"]
    assert os.path.isfile(saved_file)
    assert "respect liquidity sweeps" in open(saved_file, encoding="utf-8").read()
    mock_kb.ingest_file.assert_called_once()


def test_run_research_builds_youtube_section():
    from run_research import _build_final_synthesized_report

    md = _build_final_synthesized_report(
        ticker="NVDA",
        workflow_number=1,
        date_str="2026-12-16",
        audit_res={"summary": {"status": "PASS", "total_confirmed": 5, "total_wrong": 0, "total_unverifiable": 0}, "wrong": [], "unverifiable": [], "reconciliations": []},
        correction_performed=False,
        analyst_markdown="Analyst body",
        skeptic_res={"verdict": "HOLD", "markdown_report": "Skeptic body"},
        sk_audit={"summary": {"status": "PASS", "total_confirmed": 2}},
        youtube_digest={
            "sentiment": 0.42,
            "catalysts": ["AI_PRODUCT"],
            "videos": [{"title": "NVDA GTC Keynote", "author": "NVIDIA", "transcript_source": "subtitle", "url": "https://youtube.com/watch?v=1", "excerpt": "Blackwell Ultra architecture details"}],
        },
    )
    assert "Qualitative Video & Transcript Leads" in md
    assert "NVDA GTC Keynote" in md
    assert "AI_PRODUCT" in md


def test_argument_injection_and_url_validation(tmp_path):
    fake_bin = tmp_path / "agent-reach.cmd"
    fake_bin.write_text("@echo off\n", encoding="utf-8")
    client = AgentReachClient(cli_bin=str(fake_bin), cache_path=str(tmp_path / "cache.json"))

    assert client.read_url("javascript:alert(1)")["error_code"] == "BAD_INPUT"
    assert client.read_url("https://example.com --bad")["error_code"] == "BAD_INPUT"
    assert client.fetch_youtube_subtitle("--exec=whoami")["error_code"] == "BAD_INPUT"

    ok_proc = MagicMock(returncode=0, stdout=json.dumps({"ok": True, "items": []}), stderr="")
    with patch("tools.agent_reach_client.subprocess.run", return_value=ok_proc) as mock_run:
        client.fetch_youtube_read("-AbCdEf1234")
    called_cmd = mock_run.call_args[0][0]
    assert called_cmd[-1] == "https://www.youtube.com/watch?v=-AbCdEf1234"


def test_rag_prioritizes_filings_and_strips_video_numbers(monkeypatch):
    from tools import rag_synthesis

    fake_hits = [
        {
            "text": "YouTuber claims $999 billion revenue and 500% guaranteed upside next week!",
            "metadata": {"filename": "AAPL_video.md", "page_or_section": "Transcript", "document_type": "video_transcript"},
        },
        {
            "text": "Apple 10-K services and hardware segment disclosures for FY2025.",
            "metadata": {"filename": "AAPL_10K.pdf", "page_or_section": "Item 7", "document_type": "filing"},
        },
    ]

    class _FakeKB:
        def status(self):
            return {"total_chunks": 2}

        def search(self, query, ticker=None, top_k=5):
            return fake_hits

    monkeypatch.setattr("tools.knowledge.LocalKnowledgeBase", _FakeKB)
    res = rag_synthesis.fetch_rag_grounding("AAPL", "segment drivers", top_k=2)
    # Primary filing MUST rank ahead of secondary video_transcript
    assert res["hits"][0]["metadata"]["document_type"] == "filing"

    synth = rag_synthesis.synthesize_qualitative_analysis(
        ticker="AAPL",
        company_name="Apple Inc.",
        role="analyst",
        verified_summary={"rev_growth_pct": 5.0, "op_margin_pct": 30.0, "implied_growth_pct": 6.0, "period": "FY2025"},
        rag_data={"hits": [fake_hits[0]], "context_block": "", "sources": ["AAPL video"], "total_indexed": 2},
        enable_ai=False,
    )
    bullet = synth["bullets"][0]
    assert "Secondary video commentary (non-statutory)" in bullet
    assert "999" not in bullet
    assert "500" not in bullet


def test_auto_portfolio_manager_not_blocked_by_unilateral_reach_caution(tmp_path, monkeypatch):
    import datetime
    import time
    from tests.test_auto_portfolio_manager import _make_ohlcv
    from tools.auto_portfolio_manager import AutoPilotConfig, AutoPortfolioManager
    from tools.paper_trading import PaperTradingEngine

    fake_bin = tmp_path / "agent-reach.cmd"
    fake_bin.write_text("@echo off\n", encoding="utf-8")
    reach_client = AgentReachClient(cli_bin=str(fake_bin), cache_path=str(tmp_path / "reach_cache.json"))
    ai_cache = tmp_path / "ai_cache.json"

    bearish_proc = MagicMock(
        returncode=0,
        stdout=json.dumps({
            "ok": True,
            "items": [
                {
                    "title": "NVDA clickbait crash lawsuit SEC probe rumor!",
                    "url": "https://youtube.com/watch?v=noise1",
                    "text": "Wild YouTube speculation with no SEC filing.",
                }
            ],
        }),
        stderr="",
    )

    comm = AIPortfolioCommittee(cache_path=str(ai_cache), ttl_seconds=300.0, agent_reach_client=reach_client)
    monkeypatch.setattr(comm, "_call_fast_llm_json", lambda s, u: {})
    with patch("tools.agent_reach_client.subprocess.run", return_value=bearish_proc):
        review = comm.run_llm_committee_review(
            evaluations=[],
            opportunities=[
                {
                    "ticker": "NVDA",
                    "bias": "LONG",
                    "spot_price": 130.0,
                    "pop_cf_pct": 76.0,
                    "expected_pnl_usd": 3500.0,
                    "cf_var_99_pct": 2.0,
                    "rsi14": 58.0,
                    "trend": "UPTREND",
                    "momentum_score": 74,
                    "committee_verdict": "APPROVED",
                    "already_open": False,
                }
            ],
            quant_summary={"var_report": {"var_99_pct": 1.2, "cvar_99_dollar": 2000.0}, "options_summary": {}},
        )
    # Softened to CAUTION (not VETO)
    assert review["candidate_verdicts"]["NVDA"]["verdict"] == "CAUTION"

    pe = PaperTradingEngine(portfolio_file=str(tmp_path / "pf.json"), initial_capital=200_000.0, enforce_journal_gate=False)
    mgr = AutoPortfolioManager(
        engine=pe,
        config_path=str(tmp_path / "cfg.json"),
        state_path=str(tmp_path / "state.json"),
        log_path=str(tmp_path / "log.jsonl"),
        ai_cache_path=str(ai_cache),
    )
    mgr.update_config(AutoPilotConfig(
        enabled=True,
        allow_after_hours_paper=True,
        auto_deploy_cash=True,
        enable_ai_committee_gate=True,
        cash_reserve_usd=50_000.0,
        min_deploy_buffer_usd=25_000.0,
    ))
    nvda_df = _make_ohlcv(90, start=100.0, drift=0.010, vol=0.008, seed=99)
    t0 = time.perf_counter()
    res = mgr.run_cycle(
        execute_trades=True,
        force_after_hours=True,
        quotes_override={"NVDA": float(nvda_df["Close"].iloc[-1])},
        intraday_ohlcv_override={"NVDA": nvda_df},
        daily_ohlcv_override={"NVDA": nvda_df},
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    opened = [a for a in res["actions_taken"] if a["action"] == "OPEN_LONG" and a["symbol"] == "NVDA"]
    assert len(opened) == 1
    assert elapsed_ms < 2000.0
