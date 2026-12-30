#!/usr/bin/env python3
"""
run_research.py - Autonomous Pipeline Orchestrator (Upgrade 4)
Orchestrates:
  Analyst Agent (Playbook Workflow)
    -> Verifier Agent (Audit & Re-fetch)
    -> [Conditional Correction Round 1]
    -> Skeptic Agent (Adversarial Bear Case & Sensitivity Grid)
    -> Final Synthesized Report

Usage:
    python run_research.py <ticker> [workflow_number]
    e.g. python run_research.py AAPL 1
    e.g. python run_research.py TCS.NS 1
"""

import os
import re
import sys
import argparse
import datetime
import shutil
import tempfile
from typing import Dict, Any, List, Optional

# Ensure UTF-8 output on Windows
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

from tools.ledger import ProvenanceLedger
from agents.runtime import EventEmitter

# Heavy pipeline agent classes are loaded lazily on first `run_pipeline()` call so
# `--plan` dry-runs execute instantaneously with zero heavy RAG/data imports.
AnalystAgent: Any = None
ReportVerifier: Any = None
SkepticAgent: Any = None


def _ensure_pipeline_agents() -> None:
    global AnalystAgent, ReportVerifier, SkepticAgent
    if AnalystAgent is None:
        from agents.analyst import AnalystAgent as _AnalystAgent
        AnalystAgent = _AnalystAgent
    if ReportVerifier is None:
        from agents.verifier import ReportVerifier as _ReportVerifier
        ReportVerifier = _ReportVerifier
    if SkepticAgent is None:
        from agents.skeptic import SkepticAgent as _SkepticAgent
        SkepticAgent = _SkepticAgent


def _sanitize_identifier(value: str, label: str = "input") -> str:
    """Sanitize a user-supplied identifier (e.g., ticker) for safe use in filesystem paths."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "", os.path.basename(value.strip()))
    if not cleaned or cleaned in (".", ".."):
        raise ValueError(f"Invalid {label}: {value!r}")
    return cleaned


def _contain_path(base_dir: str, filename: str) -> str:
    """Resolve filename inside base_dir and enforce path containment."""
    base = os.path.realpath(base_dir)
    safe_name = os.path.basename(filename)
    target = os.path.realpath(os.path.join(base, safe_name))
    if not target.startswith(base + os.sep):
        raise ValueError(f"Path escapes base directory {base!r}: {filename!r}")
    return target

def build_research_plan(
    ticker: str,
    workflow_number: int = 1,
    *,
    perform_refetch: bool = True,
    strict_audit: bool = False,
    enable_nvidia: bool = False,
    enable_rag: bool = True,
    enable_reach_youtube: bool = False,
) -> Dict[str, Any]:
    """Build a structured dry-run research plan without making any network or LLM calls."""
    clean_ticker = _sanitize_identifier(ticker.strip().upper(), label="ticker")
    stages: List[Dict[str, Any]] = [
        {
            "stage": 1,
            "name": "AnalystAgent",
            "action": f"Execute Playbook Workflow {workflow_number} for {clean_ticker}",
            "ai_enabled": bool(enable_nvidia),
            "rag_enabled": bool(enable_rag),
            "youtube_leads": bool(enable_reach_youtube),
        },
        {
            "stage": 2,
            "name": "ReportVerifier",
            "action": "Audit analyst report against HMAC-SHA256 ProvenanceLedger",
            "perform_refetch": bool(perform_refetch),
            "strict_audit": bool(strict_audit),
            "max_correction_rounds": 1,
        },
        {
            "stage": 3,
            "name": "SkepticAgent",
            "action": "Run adversarial bear-case audit & sensitivity grid",
            "ai_enabled": bool(enable_nvidia),
        },
        {
            "stage": 4,
            "name": "Synthesizer",
            "action": "Compile final boardroom dossier with provenance audit header",
            "outputs": ["analyst_report.md", "verification_audit.md", "skeptic_review.md", "final_report.md"],
        },
    ]
    return {
        "mode": "plan",
        "ticker": clean_ticker,
        "workflow_number": int(workflow_number),
        "network_calls_made": 0,
        "llm_calls_made": 0,
        "stages": stages,
        "checks": [
            "HMAC-SHA256 ProvenanceLedger integrity verification",
            "Single-round error correction on factual discrepancies",
            "Skeptic adversarial review & audit gate",
        ],
    }


def _format_plan_text(plan: Dict[str, Any]) -> str:
    lines = [
        f"Research Plan (DRY RUN — 0 network/LLM calls): {plan['ticker']} (Workflow {plan['workflow_number']})",
        "Stages:",
    ]
    for st in plan["stages"]:
        lines.append(f"  [{st['stage']}/4] {st['name']}: {st['action']}")
    lines.append("Checks:")
    for chk in plan["checks"]:
        lines.append(f"  - {chk}")
    lines.append("Re-run without --plan to execute.")
    return "\n".join(lines)


def build_intelligence_plan(
    ticker: str,
    *,
    offline: bool = False,
    enable_nvidia: bool = False,
    division_timeout_s: float = 45.0,
    wall_time_s: float = 120.0,
    max_concurrent_data_calls: int = 8,
    max_turn_tokens: int = 64_000,
) -> Dict[str, Any]:
    """Build a structured dry-run 23-agent Market Intelligence plan with zero network/LLM calls."""
    from agents.market_intelligence.schemas import get_agent_registry, verify_disjoint_scopes

    clean_ticker = _sanitize_identifier(ticker.strip().upper(), label="ticker")
    registry = get_agent_registry()
    scope_ok, scope_errors = verify_disjoint_scopes()
    tier_counts = {"chief": 0, "lead": 0, "specialist": 0}
    agents_plan: List[Dict[str, Any]] = []
    for spec in registry:
        tier_counts[spec.tier] += 1
        agents_plan.append(
            {
                "agent_id": spec.agent_id,
                "name": spec.name,
                "tier": spec.tier,
                "division": spec.division,
                "parent_id": spec.parent_id,
                "owned_inputs": list(spec.owned_inputs),
            }
        )
    return {
        "mode": "plan",
        "pipeline_mode": "intelligence",
        "ticker": clean_ticker,
        "offline": bool(offline),
        "enable_nvidia": bool(enable_nvidia),
        "total_agents": len(registry),
        "tier_counts": tier_counts,
        "disjoint_scopes_verified": bool(scope_ok),
        "scope_errors": list(scope_errors),
        "network_calls_made": 0,
        "llm_calls_made": 0,
        "budget": {
            "division_timeout_s": float(division_timeout_s),
            "wall_time_s": float(wall_time_s),
            "max_concurrent_data_calls": int(max_concurrent_data_calls),
            "max_turn_tokens": int(max_turn_tokens),
        },
        "agents": agents_plan,
        "checks": [
            "TurnScope single-flight coalescing & transient-failure eviction",
            "Per-division wall-clock timeout graceful degradation",
            "Zero-copy ProvenanceLedger payload & input_refs lineage",
            "PIT-safe lesson injection (resolved_date <= as_of_date)",
            "Hard firewall isolating Division 5 Independent Research Review",
        ],
    }


def _format_intelligence_plan_text(plan: Dict[str, Any]) -> str:
    tc = plan["tier_counts"]
    budget = plan["budget"]
    lines = [
        f"Market Intelligence Plan (DRY RUN — 0 network/LLM calls): {plan['ticker']}",
        f"Hierarchy: {plan['total_agents']} agents ({tc['chief']} Chief, {tc['lead']} Leads, {tc['specialist']} Specialists)",
        f"Disjoint Scopes Verified: {plan['disjoint_scopes_verified']}",
        (
            f"Budget: division_timeout={budget['division_timeout_s']:.0f}s | "
            f"wall_time={budget['wall_time_s']:.0f}s | "
            f"max_concurrent_data_calls={budget['max_concurrent_data_calls']} | "
            f"max_turn_tokens={budget['max_turn_tokens']}"
        ),
        "Roster & Owned Inputs:",
    ]
    for a in plan["agents"]:
        indent = "" if a["tier"] == "chief" else ("  " if a["tier"] == "lead" else "    ")
        owned = ", ".join(a["owned_inputs"]) if a["owned_inputs"] else "none"
        lines.append(f"{indent}- [{a['tier']}] {a['name']} ({a['agent_id']}): {owned}")
    lines.append("Checks:")
    for chk in plan["checks"]:
        lines.append(f"  - {chk}")
    lines.append("Re-run without --plan to execute.")
    return "\n".join(lines)


def run_pipeline(
    ticker: str,
    workflow_number: int = 1,
    output_dir: Optional[str] = None,
    perform_refetch: bool = True,
    strict_audit: bool = False,
    enable_nvidia: bool = False,
    enable_rag: bool = True,
    enable_ai: Optional[bool] = None,
    enable_reach_youtube: bool = False,
    agent_reach_client: Optional[Any] = None,
    progress_callback: Optional[Any] = None,
    event_emitter: Optional[EventEmitter] = None,
    quiet: bool = False,
    **kwargs
) -> Dict[str, Any]:
    """
    Execute full autonomous research pipeline for a given ticker and workflow.
    """
    emitter = event_emitter

    def _emit(event_type: str, payload: Dict[str, Any]) -> None:
        if emitter is not None:
            emitter.emit(event_type, payload)

    def _notify(msg: str):
        if not quiet:
            print(msg, flush=True)
        if progress_callback:
            try:
                progress_callback(msg)
            except Exception:
                pass

    # Support argument aliases
    if "workflow" in kwargs:
        workflow_number = int(kwargs["workflow"])
    if "strict" in kwargs:
        strict_audit = bool(kwargs["strict"])

    # Auto-resolve company name if user provided one
    try:
        from tools.ticker_search import lookup_primary_ticker
        resolved = lookup_primary_ticker(ticker)
        if resolved:
            ticker = resolved
    except Exception:
        pass

    ticker = _sanitize_identifier(ticker.strip().upper(), label="ticker")
    date_str = datetime.datetime.now().strftime("%Y-%m-%d")
    if output_dir is not None:
        raw_dir = os.fspath(output_dir)
        if "\x00" in raw_dir:
            raise ValueError("Unsafe output directory path")
        resolved_dir = os.path.normpath(os.path.realpath(raw_dir))
        reports_base = os.path.normpath(os.path.realpath("reports"))
        cwd_base = os.path.normpath(os.path.realpath(os.getcwd()))
        temp_base = os.path.normpath(os.path.realpath(tempfile.gettempdir()))
        if resolved_dir.startswith(reports_base + os.sep):
            target_dir = resolved_dir
        elif resolved_dir.startswith(cwd_base + os.sep):
            target_dir = resolved_dir
        elif resolved_dir.startswith(temp_base + os.sep):
            target_dir = resolved_dir
        else:
            raise ValueError(f"Unsafe output directory path: {output_dir!r}")
    else:
        reports_base = os.path.normpath(os.path.realpath("reports"))
        raw_folder = f"{ticker}_{date_str}"
        if "\x00" in raw_folder:
            raise ValueError(f"Unsafe report directory path: {raw_folder!r}")
        safe_folder_name = re.sub(r"[^A-Za-z0-9._-]", "", os.path.basename(raw_folder.strip()))
        if not safe_folder_name or safe_folder_name in (".", "..") or ".." in safe_folder_name:
            raise ValueError(f"Invalid report directory: {raw_folder!r}")
        target_dir = os.path.normpath(os.path.realpath(os.path.join(reports_base, safe_folder_name)))
        if os.path.commonpath([reports_base, target_dir]) != reports_base:
            raise ValueError(f"Unsafe report directory path: {safe_folder_name!r}")
        if not target_dir.startswith(reports_base + os.sep):
            raise ValueError(f"Unsafe report directory path: {safe_folder_name!r}")
    os.makedirs(target_dir, exist_ok=True)

    if not quiet:
        print("\n=======================================================")
        print(f"🚀 STARTING RESEARCH PIPELINE: {ticker} (Workflow {workflow_number})")
        print(f"📁 Destination Directory: {target_dir}")
        print("=======================================================")
    _emit("agent.started", {"ticker": ticker, "workflow_number": workflow_number, "target_dir": target_dir})

    # -------------------------------------------------------------------------
    # STAGE 1: Analyst Agent
    # -------------------------------------------------------------------------
    _ensure_pipeline_agents()
    use_ai = enable_nvidia if enable_ai is None else bool(enable_ai)
    _notify(f"[Stage 1/4] 👨‍💼 Analyst Agent: Executing Workflow {workflow_number} (AI={use_ai}, RAG={enable_rag})...")
    analyst_ledger = ProvenanceLedger(run_id=f"{ticker}_analyst_{date_str}")
    youtube_digest: Dict[str, Any] = {}
    if enable_reach_youtube:
        try:
            from tools.agent_reach_client import AgentReachClient

            rc = agent_reach_client or AgentReachClient()
            if rc.is_available():
                youtube_digest = rc.fetch_youtube_research_digest(ticker, max_videos=2, ledger=analyst_ledger)
                _notify(f"  ✓ Agent Reach YouTube leads: {youtube_digest.get('video_count', 0)} video(s) (sentiment={youtube_digest.get('sentiment', 0.0):+.2f})")
        except Exception:
            youtube_digest = {}
    analyst = AnalystAgent(ledger=analyst_ledger)
    analyst_res = analyst.run_workflow(
        ticker=ticker,
        workflow_number=workflow_number,
        enable_ai=use_ai,
        enable_rag=enable_rag,
    )

    analyst_report_path = _contain_path(target_dir, "analyst_report.md")
    analyst_sidecar_path = _contain_path(target_dir, "analyst_report.provenance.json")

    with open(analyst_report_path, "w", encoding="utf-8") as f:
        f.write(analyst_res["markdown_report"])
    analyst_res["ledger"].save_sidecar(analyst_sidecar_path)
    _notify(
        f"  ✓ Analyst report written to {os.path.basename(analyst_report_path)} "
        f"({len(analyst_res['ledger'].entries)} ledger entries | KB chunks: {analyst_res.get('kb_chunks_used', 0)} | Synthesis: {analyst_res.get('ai_model', 'deterministic')})"
    )
    _emit(
        "ledger.recorded",
        {
            "stage": "analyst",
            "entry_count": len(analyst_res["ledger"].entries),
            "report_path": analyst_report_path,
        },
    )

    # -------------------------------------------------------------------------
    # STAGE 2: Verifier Agent & Single-Round Error Correction
    # -------------------------------------------------------------------------
    _notify("[Stage 2/4] 🛡️ Verifier Agent: Auditing analyst report against ledger...")
    verifier = ReportVerifier(
        report_path=analyst_report_path,
        ledger_path=analyst_sidecar_path,
        perform_refetch=perform_refetch
    )
    audit_res = verifier.audit()
    summary = audit_res["summary"]
    _notify(f"  ✓ Audit Result: {summary['status']} ({summary['total_confirmed']} Confirmed, {summary['total_wrong']} Wrong, {summary['total_unverifiable']} Unverifiable)")

    correction_performed = False
    if summary["total_wrong"] > 0:
        _notify(f"  ⚠️ Discrepancy detected: {summary['total_wrong']} wrong figure(s) identified. Triggering Analyst Correction Round 1...")

        corrected_report_text, updated_ledger = analyst.correct_report(
            wrong_items=audit_res["wrong"],
            report_text=analyst_res["markdown_report"],
            ledger=analyst_res["ledger"]
        )

        with open(analyst_report_path, "w", encoding="utf-8") as f:
            f.write(corrected_report_text)
        updated_ledger.save_sidecar(analyst_sidecar_path)
        analyst_res["markdown_report"] = corrected_report_text
        analyst_res["ledger"] = updated_ledger
        correction_performed = True

        _notify("  ✓ Analyst completed correction round. Re-verifying...")
        verifier = ReportVerifier(
            report_path=analyst_report_path,
            ledger_path=analyst_sidecar_path,
            perform_refetch=perform_refetch
        )
        audit_res = verifier.audit()
        summary = audit_res["summary"]
        _notify(f"  ✓ Post-Correction Audit Result: {summary['status']} ({summary['total_confirmed']} Confirmed)")
        non_mem_unv = max(0, summary.get("total_unverifiable", 0) - summary.get("tagged_memory_claims", 0))
        if summary.get("total_wrong", 0) > 0 or (strict_audit and (non_mem_unv > 0 or summary.get("status") in ("FAIL", "FLAGGED"))):
            raise RuntimeError(
                f"Institutional Hard Stop: Report audit status is {summary.get('status')} with {summary.get('total_wrong', 0)} uncorrected erroneous figure(s) and {non_mem_unv} untagged unverifiable items. Pipeline halted under default-deny policy."
            )
    elif strict_audit and (summary.get("status") in ("FAIL", "FLAGGED") or (summary.get("total_unverifiable", 0) - summary.get("tagged_memory_claims", 0)) > 0):
        non_mem_unv = max(0, summary.get("total_unverifiable", 0) - summary.get("tagged_memory_claims", 0))
        raise RuntimeError(
            f"Institutional Hard Stop: Initial report audit failed with status {summary.get('status')} containing {non_mem_unv} untagged unverifiable items. Pipeline halted under default-deny policy."
        )
    elif summary.get("total_wrong", 0) > 0:
        raise RuntimeError(
            f"Institutional Hard Stop: Initial report audit failed with {summary.get('total_wrong', 0)} erroneous figures."
        )

    verification_audit_path = _contain_path(target_dir, "verification_audit.md")
    audit_filename = f"{os.path.splitext(os.path.basename(analyst_report_path))[0]}.audit.md"
    gen_audit_path = _contain_path(target_dir, audit_filename)
    if os.path.exists(gen_audit_path) and gen_audit_path != verification_audit_path:
        shutil.copyfile(gen_audit_path, verification_audit_path)

    # -------------------------------------------------------------------------
    # STAGE 3: Skeptic Agent
    # -------------------------------------------------------------------------
    _notify("[Stage 3/4] 🐻 Skeptic Agent: Executing adversarial stress-testing...")
    skeptic_ledger = ProvenanceLedger(run_id=f"{ticker}_skeptic_{date_str}")
    skeptic = SkepticAgent(ledger=skeptic_ledger)
    skeptic_res = skeptic.evaluate_thesis(**analyst_res["skeptic_inputs"], enable_nvidia=enable_nvidia)

    skeptic_report_path = _contain_path(target_dir, "skeptic_review.md")
    skeptic_sidecar_path = _contain_path(target_dir, "skeptic_review.provenance.json")

    with open(skeptic_report_path, "w", encoding="utf-8") as f:
        f.write(skeptic_res["markdown_report"])
    skeptic_res["ledger"].save_sidecar(skeptic_sidecar_path)

    sk_verifier = ReportVerifier(
        report_path=skeptic_report_path,
        ledger_path=skeptic_sidecar_path,
        perform_refetch=perform_refetch
    )
    sk_audit = sk_verifier.audit()
    _notify(f"  ✓ Skeptic review written: Audit = {sk_audit['summary']['status']}, Verdict = {skeptic_res['verdict']}")
    if strict_audit and (sk_audit["summary"].get("total_wrong", 0) > 0 or sk_audit["summary"].get("status") in ("FAIL", "FLAGGED")):
        raise RuntimeError(
            f"Institutional Hard Stop: Skeptic report failed strict audit with status {sk_audit['summary'].get('status')} ({sk_audit['summary'].get('total_wrong', 0)} wrong, {sk_audit['summary'].get('total_unverifiable', 0)} unverifiable). Pipeline halted under default-deny policy."
        )
    elif sk_audit["summary"].get("total_wrong", 0) > 0 and not quiet:
        print(f"  ⚠️ Non-strict mode: Skeptic audit noted {sk_audit['summary'].get('total_wrong', 0)} discrepancies under live refetch. Documenting transparently in synthesized memorandum.")

    # -------------------------------------------------------------------------
    # STAGE 4: Final Synthesized Report
    # -------------------------------------------------------------------------
    _notify("[Stage 4/4] 📑 Synthesizing Final Comprehensive Research Dossier...")
    final_report_path = _contain_path(target_dir, "final_report.md")

    final_content = _build_final_synthesized_report(
        ticker=ticker,
        workflow_number=workflow_number,
        date_str=date_str,
        audit_res=audit_res,
        correction_performed=correction_performed,
        analyst_markdown=analyst_res["markdown_report"],
        skeptic_res=skeptic_res,
        sk_audit=sk_audit,
        youtube_digest=youtube_digest,
    )

    with open(final_report_path, "w", encoding="utf-8") as f:
        f.write(final_content)

    _notify(f"  ✓ Final Boardroom Report synthesized: {os.path.basename(final_report_path)}")
    if not quiet:
        print("\n=======================================================")
        print(f"✅ PIPELINE COMPLETE FOR {ticker}!")
        print(f"Overall Status: {audit_res['summary']['status']} (Analyst) | {sk_audit['summary']['status']} (Skeptic)")
        print(f"All artifacts saved in: {target_dir}")
        print("=======================================================\n")
    _emit(
        "agent.completed",
        {
            "status": "COMPLETE",
            "ticker": ticker,
            "analyst_audit_status": audit_res["summary"]["status"],
            "skeptic_audit_status": sk_audit["summary"]["status"],
            "final_report_path": final_report_path,
        },
    )

    return {
        "status": "COMPLETE",
        "ticker": ticker,
        "workflow_number": workflow_number,
        "target_dir": target_dir,
        "report_dir": target_dir,
        "final_report_path": final_report_path,
        "analyst_report_path": analyst_report_path,
        "skeptic_report_path": skeptic_report_path,
        "verification_audit_path": verification_audit_path,
        "audit_summary": audit_res["summary"],
        "skeptic_audit_summary": sk_audit["summary"],
        "skeptic_verdict": skeptic_res["verdict"],
        "correction_performed": correction_performed,
        "kb_chunks_used": analyst_res.get("kb_chunks_used", 0),
        "rag_sources": analyst_res.get("rag_sources", []),
        "ai_model": analyst_res.get("ai_model", "deterministic-template"),
        "ai_generated": analyst_res.get("ai_generated", False),
        "youtube_videos_found": int(youtube_digest.get("video_count", 0) or 0),
    }

def _build_final_synthesized_report(
    ticker: str,
    workflow_number: int,
    date_str: str,
    audit_res: Dict[str, Any],
    correction_performed: bool,
    analyst_markdown: str,
    skeptic_res: Dict[str, Any],
    sk_audit: Dict[str, Any],
    youtube_digest: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Construct the final unified report containing:
    1. Top: Verification Audit results (status, what failed, what could not be checked, reconciliations).
    2. Middle: Analyst Agent's research work.
    3. End: Skeptic Agent's adversarial bear case & sensitivity grid.
    """
    summary = audit_res["summary"]
    reconciliations = audit_res.get("reconciliations", [])
    wrong_items = audit_res.get("wrong", [])
    unverifiable_items = audit_res.get("unverifiable", [])

    # Format what failed
    what_failed_md = ""
    if wrong_items:
        what_failed_md += "#### ❌ Discrepancies / Failed Figures\n"
        for item in wrong_items:
            what_failed_md += f"- **[Line {item.get('line', 'N/A')}] [{item.get('ledger_id', 'N/A')}]**: {item.get('claim')}\n  - Reason: {item.get('failure_reason', 'Figure does not match source or ledger.')}\n"
    else:
        what_failed_md += "_None. Zero numerical discrepancies identified across audited financial statements and calculations._\n"

    # Format what could not be checked
    what_could_not_be_checked_md = ""
    if unverifiable_items:
        what_could_not_be_checked_md += "#### ⚠️ Unverified Claims & Unchecked Elements\n"
        for item in unverifiable_items:
            what_could_not_be_checked_md += f"- **[Line {item.get('line', 'N/A')}] [{item.get('error_type', 'UNVERIFIED')}]**: {item.get('claim')}\n  - *Detail:* {item.get('reason')}\n"
    else:
        what_could_not_be_checked_md += "_None. All assertions backed by primary sources._\n"

    # Format reconciliations
    reconciliations_md = ""
    if reconciliations:
        reconciliations_md += "\n#### ⚖️ Reported Headline vs Statutory Reconciliations\n"
        reconciliations_md += "| Metric | Derived / Statutory | Company Headline | Delta | Status | Explanation |\n"
        reconciliations_md += "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
        for rec in reconciliations:
            reconciliations_md += f"| {rec['metric']} | `{rec['derived_val']}` [{rec['derived_id']}] | `{rec['headline_val']}` [{rec['headline_id']}] | {rec['delta']:+.2f} | **{rec['status']}** | {rec['explanation']} |\n"

    correction_note = "✅ **None Required** (Initial draft passed all numerical verifications)."
    if correction_performed:
        correction_note = "⚠️ **Correction Round 1 Executed** (Discrepancies identified on initial pass were successfully repaired by Analyst Agent)."

    final_md = f"""# Comprehensive Research Dossier: {ticker}
**Workflow:** Playbook Workflow {workflow_number}
**Dossier Date:** {date_str}
**Generated By:** Autonomous Research Orchestrator
**Audit Status:** **{summary['status']}**

---

## 🛡️ I. Verification Audit Results (Top Section)

> **Audit Status:** **{summary['status']}**
> **Figures Confirmed:** {summary['total_confirmed']} | **Wrong Figures:** {summary['total_wrong']} | **Unverified Flags:** {summary['total_unverifiable']}
> **Correction Round:** {correction_note}

### 1. What Failed
{what_failed_md}

### 2. What Could Not Be Checked / Audited
{what_could_not_be_checked_md}
{reconciliations_md}

---

## 📊 II. Analyst Research Report (Middle Section)

{analyst_markdown}

---

## 🐻 III. Skeptic Adversarial Review (End Section)

> **Adversarial Verdict:** **{skeptic_res['verdict']}**
> **Skeptic Verifier Status:** **{sk_audit['summary']['status']}** ({sk_audit['summary']['total_confirmed']} Confirmed Claims)

{skeptic_res['markdown_report']}
"""
    if youtube_digest and youtube_digest.get("videos"):
        yt_lines = [
            "\n---\n",
            "## 🎥 IV. Qualitative Video & Transcript Leads (Agent Reach — Non-Statutory)\n",
            f"> **Sentiment:** `{youtube_digest.get('sentiment', 0.0):+.2f}` | **Catalysts:** {', '.join(youtube_digest.get('catalysts') or ['None'])}\n",
            "> *Note: Qualitative interview/commentary leads only; all statutory financial figures remain anchored to SEC filings.*\n",
        ]
        for v in youtube_digest["videos"]:
            excerpt = str(v.get("excerpt") or "").replace("\n", " ").strip()[:240]
            yt_lines.append(
                f"- **{v.get('title', 'Video')}** ({v.get('author', 'YouTube')}, `{v.get('transcript_source', 'snippet')}`): "
                f"{v.get('url', '')}\n  - *Excerpt:* {excerpt}...\n"
            )
        final_md += "".join(yt_lines)

    final_md += """
---
*Autonomous research pipeline completed. All assertions and stress models anchored in Provenance Ledger records.*
"""
    return final_md

def main():
    parser = argparse.ArgumentParser(description="Autonomous Research Pipeline Orchestrator")
    parser.add_argument("ticker", type=str, help="Ticker symbol (e.g. AAPL, TCS.NS, MSFT)")
    parser.add_argument("workflow", type=int, nargs="?", default=1, help="Playbook workflow number (default: 1)")
    parser.add_argument("--mode", choices=["legacy", "intelligence"], default="legacy", help="Execution mode (default: legacy)")
    parser.add_argument("--offline", action="store_true", help="Run intelligence mode without live network fetches")
    parser.add_argument("--no-refetch", action="store_true", help="Disable live network re-fetch in Verifier")
    parser.add_argument("--output-dir", type=str, default=None, help="Custom output directory")
    parser.add_argument("--enable-nvidia", action="store_true", help="Enable NVIDIA NIM AI synthesis & adversarial stress-testing")
    parser.add_argument("--no-rag", action="store_true", help="Disable ChromaDB RAG excerpt retrieval")
    parser.add_argument("--youtube", action="store_true", help="Enrich final dossier with non-statutory Agent Reach YouTube research leads")
    parser.add_argument("--strict", action="store_true", help="Enforce strict provenance audit hard-stop")
    parser.add_argument("--plan", action="store_true", help="Print structured research plan and exit with zero network/LLM calls")
    parser.add_argument("--json", action="store_true", help="Emit typed AgentEvent NDJSON lines to stdout")

    args = parser.parse_args()
    if args.plan:
        if args.mode == "intelligence":
            plan = build_intelligence_plan(
                ticker=args.ticker,
                offline=args.offline,
                enable_nvidia=args.enable_nvidia,
            )
            text_formatter = _format_intelligence_plan_text
        else:
            plan = build_research_plan(
                ticker=args.ticker,
                workflow_number=args.workflow,
                perform_refetch=not args.no_refetch,
                strict_audit=args.strict,
                enable_nvidia=args.enable_nvidia,
                enable_rag=not args.no_rag,
                enable_reach_youtube=args.youtube,
            )
            text_formatter = _format_plan_text
        if args.json:
            ev = EventEmitter(run_id=f"plan_{plan['ticker']}")
            event = ev.emit("plan.updated", plan)
            print(event.to_ndjson_line(), flush=True)
        else:
            print(text_formatter(plan), flush=True)
        return

    safe_output_dir = None
    if args.output_dir:
        cwd_base = os.path.realpath(os.getcwd())
        safe_rel = os.path.normpath(args.output_dir)
        target_out = os.path.realpath(os.path.join(cwd_base, safe_rel))
        if not target_out.startswith(cwd_base + os.sep):
            raise ValueError(f"Output directory must reside within workspace: {args.output_dir!r}")
        safe_output_dir = target_out

    if args.mode == "intelligence":
        from agents.market_intelligence.chief import ChiefMarketIntelligenceOfficer

        clean_ticker = _sanitize_identifier(args.ticker.strip().upper(), label="ticker")
        date_str = datetime.datetime.now().strftime("%Y-%m-%d")
        target_dir = safe_output_dir or os.path.normpath(
            os.path.realpath(os.path.join("reports", f"{clean_ticker}_{date_str}"))
        )
        os.makedirs(target_dir, exist_ok=True)

        event_cb = (lambda event: print(event.to_ndjson_line(), flush=True)) if args.json else None
        chief = ChiefMarketIntelligenceOfficer(offline=args.offline)
        report = chief.run_intelligence_brief(
            clean_ticker,
            context={"enable_llm": bool(args.enable_nvidia)},
            event_callback=event_cb,
        )
        markdown = chief.render_markdown(report)

        brief_path = _contain_path(target_dir, "market_intelligence_brief.md")
        sidecar_path = _contain_path(target_dir, "market_intelligence_brief.provenance.json")
        with open(brief_path, "w", encoding="utf-8") as f:
            f.write(markdown)
        chief.ledger.save_sidecar(sidecar_path)

        if not args.json:
            print(markdown)
            print(f"\n[Saved Market Intelligence Brief to {brief_path}]")
        return

    emitter = None
    if args.json:
        emitter = EventEmitter(
            run_id=f"{args.ticker.strip().upper()}_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}",
            sink=lambda event: print(event.to_ndjson_line(), flush=True),
        )

    run_pipeline(
        ticker=args.ticker,
        workflow_number=args.workflow,
        output_dir=safe_output_dir,
        perform_refetch=not args.no_refetch,
        strict_audit=args.strict,
        enable_nvidia=args.enable_nvidia,
        enable_rag=not args.no_rag,
        enable_reach_youtube=args.youtube,
        event_emitter=emitter,
        quiet=bool(args.json),
    )

if __name__ == "__main__":
    main()
