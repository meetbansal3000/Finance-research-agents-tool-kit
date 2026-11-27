"""
tests/test_rag_synthesis.py - Unit & Integration Tests for ChromaDB RAG + AI Qualitative Synthesis
"""

from tools.rag_synthesis import (
    fetch_rag_grounding,
    format_verifiable_ai_lines,
    synthesize_qualitative_analysis,
)
from agents.verifier import ReportVerifier


def test_format_verifiable_ai_lines_strips_untracked_numbers_and_tags_claims():
    raw_llm_output = (
        "### Key Qualitative Insights\n"
        "- Strong datacenter demand grew 45% to $120B against key competitors under Item 1A risks.\n"
        "- Capital discipline remains anchored to high incremental cash conversion across FY2026.\n"
        "1. Management expects multi-year ecosystem lock-in across enterprise workloads.\n"
    )
    bullets = format_verifiable_ai_lines(raw_llm_output, source_note="Context: ChromaDB nvda_10k.htm")
    assert len(bullets) == 3

    verifier = ReportVerifier.__new__(ReportVerifier)
    for b in bullets:
        assert b.startswith("- [ANALYSIS] ") or b.startswith("- [UNVERIFIED: model memory] ")
        assert verifier._extract_numbers(b) == [], f"Unexpected untracked numbers in: {b}"
        assert len(verifier._split_into_units(b)) == 1, f"Split into multiple units: {b}"


def test_synthesize_qualitative_analysis_with_mock_nim_and_rag(monkeypatch):
    from tools.nvidia_client import NvidiaNimClient

    def mock_chat(*args, **kwargs):
        return {
            "content": (
                "- Supply chain concentration poses margin headwinds across peak semiconductor demand cycles.\n"
                "- Balance sheet liquidity cushions disciplined capital allocation throughout FY2026."
            ),
            "model": "qwen/qwen3.5-122b-a10b",
            "ledger_id": "LEDGER_TEST_01",
            "offline_fallback": False,
        }

    monkeypatch.setattr(NvidiaNimClient, "chat_completion", mock_chat)
    monkeypatch.setenv("NVIDIA_API_KEY", "test-key")

    res = synthesize_qualitative_analysis(
        ticker="NVDA",
        company_name="NVIDIA Corporation",
        role="analyst",
        verified_summary={"rev_growth_pct": 65.4, "op_margin_pct": 60.5, "implied_growth_pct": 21.6, "period": "FY2026"},
        rag_data={
            "hits": [{"text": "Data center compute architecture drove primary growth.", "metadata": {"filename": "nvda_10k.htm", "page_or_section": "Item 7", "document_type": "filing"}}],
            "context_block": "[Excerpt 1]: Data center compute architecture drove primary growth.",
            "sources": ["nvda_10k.htm (filing)"],
            "total_indexed": 100,
        },
        note_disclosure={"status": "SUCCESS", "max_customer_concentration_pct": 12.0},
        enable_ai=True,
    )

    assert res["ai_generated"] is True
    assert res["kb_chunks_used"] == 1
    assert len(res["bullets"]) == 2
    assert all(b.startswith("- [") for b in res["bullets"])


def test_fetch_rag_grounding_aapl_live():
    rag = fetch_rag_grounding("AAPL", "risk factors customer concentration segment revenue", top_k=3)
    if rag["total_indexed"] > 0:
        assert len(rag["hits"]) > 0
        assert rag["context_block"] != ""


def test_run_pipeline_with_rag_and_mock_nim_strict_audit(tmp_path, monkeypatch):
    from tools.nvidia_client import NvidiaNimClient
    from run_research import run_pipeline

    def mock_chat(*args, **kwargs):
        ledger = kwargs.get("ledger")
        lid = None
        if ledger:
            lid = ledger.record(
                tool="nvidia.nim.chat_completion",
                ticker="NVDA",
                inputs={},
                output="AI qualitative synthesis completed",
                source="NVIDIA NIM (Mock)",
                source_tag="NVIDIA_NIM_INFERENCE",
            )
        return {
            "content": (
                "- Operating leverage and disciplined reinvestment support cash conversion durability.\n"
                "- Concentrated hyperscaler customer exposure creates competitive demand sensitivity."
            ),
            "model": "qwen/qwen3.5-122b-a10b",
            "ledger_id": lid or "LEDGER_NIM_TEST",
            "offline_fallback": False,
        }

    monkeypatch.setattr(NvidiaNimClient, "chat_completion", mock_chat)
    monkeypatch.setenv("NVIDIA_API_KEY", "test-key")

    res = run_pipeline(
        ticker="AAPL",
        workflow_number=1,
        output_dir=str(tmp_path / "AAPL_ai_strict"),
        perform_refetch=False,
        strict_audit=True,
        enable_nvidia=True,
        enable_rag=True,
    )
    assert res["status"] == "COMPLETE"
    assert res["ai_generated"] is True
    assert res["audit_summary"]["total_wrong"] == 0
    assert res["skeptic_audit_summary"]["total_wrong"] == 0
