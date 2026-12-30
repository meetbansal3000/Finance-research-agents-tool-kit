"""
agents/market_intelligence/chief.py - Chief Market Intelligence Officer orchestrator
coordinating the 23-agent hierarchy (1 Chief -> 5 Division Leads -> 17 Specialists).
"""

from __future__ import annotations

try:
    from dotenv import load_dotenv

    load_dotenv(override=False)
except Exception:
    pass

import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Sequence

from agents.market_intelligence.equity_division import EquityResearchLead
from agents.market_intelligence.industry_geopolitics_division import (
    HeadOfIndustryGeopoliticalResearch,
)
from agents.market_intelligence.market_activity_division import (
    HeadOfMarketActivityOwnershipResearch,
)
from agents.market_intelligence.news_division import MarketNewsResearchLead
from agents.market_intelligence.review_division import IndependentResearchReviewLead
from agents.market_intelligence.schemas import (
    CHIEF_ID,
    CHIEF_NAME,
    AgentSpec,
    ChiefIntelligenceReport,
    DivisionDossier,
    ReviewVerdict,
    get_agent_registry,
    get_org_chart_tree,
)
from agents.market_intelligence.sources import MarketIntelligenceSourceHub
from tools.ledger import ProvenanceLedger

DIVISION_ORDER: List[str] = [
    "market_news",
    "equity_research",
    "industry_geopolitics",
    "market_activity",
]

DIVISION_WEIGHTS: Dict[str, float] = {
    "equity_research": 0.35,
    "market_news": 0.25,
    "market_activity": 0.25,
    "industry_geopolitics": 0.15,
}


def _dedupe(items: Sequence[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for raw in items:
        s = str(raw or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _score_to_stance(score: int, validation_status: str, approved: bool) -> str:
    if validation_status == "FACTUAL_ERROR":
        return "Caution / Hold"
    if score >= 75:
        return "High-Conviction Buy" if approved else "Accumulate / Watchlist"
    if score >= 60:
        return "Accumulate / Watchlist"
    if score >= 45:
        return "Neutral"
    if score >= 30:
        return "Caution / Hold"
    return "Crowded Risk / Avoid"


class ChiefMarketIntelligenceOfficer:
    """
    Top-level executive orchestrator for the 23-agent Market Intelligence ecosystem.

    - Shares one memoized `MarketIntelligenceSourceHub` across Divisions 1-4.
    - Keeps Division 5 (`IndependentResearchReviewLead`) strictly isolated (ledger-only).
    - Enforces a bounded runtime verification loop on flagged divisions.
    """

    agent_id = CHIEF_ID
    agent_name = CHIEF_NAME

    def __init__(
        self,
        ledger: Optional[ProvenanceLedger] = None,
        source_hub: Optional[MarketIntelligenceSourceHub] = None,
        offline: bool = False,
        overrides: Optional[Dict[str, Any]] = None,
        max_verification_rounds: int = 1,
    ) -> None:
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        self.ledger: ProvenanceLedger = ledger or ProvenanceLedger(run_id=f"mi_{ts}")
        self.offline = bool(offline)
        self.max_verification_rounds = max(0, int(max_verification_rounds))

        self.source_hub: MarketIntelligenceSourceHub = source_hub or MarketIntelligenceSourceHub(
            ledger=self.ledger,
            overrides=overrides,
            offline=self.offline,
        )

        # Divisions 1-4 share the memoized source hub + provenance ledger
        self.news_lead = MarketNewsResearchLead(source_hub=self.source_hub, ledger=self.ledger)
        self.equity_lead = EquityResearchLead(source_hub=self.source_hub, ledger=self.ledger)
        self.industry_geo_lead = HeadOfIndustryGeopoliticalResearch(
            source_hub=self.source_hub,
            ledger=self.ledger,
        )
        self.market_activity_lead = HeadOfMarketActivityOwnershipResearch(
            source_hub=self.source_hub,
            ledger=self.ledger,
        )

        self.division_leads: Dict[str, Any] = {
            "market_news": self.news_lead,
            "equity_research": self.equity_lead,
            "industry_geopolitics": self.industry_geo_lead,
            "market_activity": self.market_activity_lead,
        }

        # Division 5 MUST remain isolated from MarketIntelligenceSourceHub
        self.review_lead = IndependentResearchReviewLead(ledger=self.ledger)

    def get_org_chart(self) -> Dict[str, Any]:
        """Return the nested 23-agent org chart tree rooted at the Chief."""
        return get_org_chart_tree()

    def get_agent_roster(self) -> List[AgentSpec]:
        """Return the canonical flat list of all 23 registered AgentSpecs."""
        return get_agent_registry()

    def get_fetch_stats(self) -> Dict[str, int]:
        """Return per-key upstream fetch counts from the shared memoized source hub."""
        return self.source_hub.get_fetch_stats()

    def _run_divisions_parallel(
        self,
        ticker: str,
        div_ids: Sequence[str],
        context: Optional[Dict[str, Any]] = None,
    ) -> tuple[Dict[str, DivisionDossier], List[str]]:
        results: Dict[str, DivisionDossier] = {}
        run_warnings: List[str] = []
        if not div_ids:
            return results, run_warnings

        def _invoke(div_id: str) -> DivisionDossier:
            lead = self.division_leads[div_id]
            return lead.run(ticker, context=context)

        max_workers = min(4, len(div_ids))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_map = {pool.submit(_invoke, div_id): div_id for div_id in div_ids}
            for future in as_completed(future_map):
                div_id = future_map[future]
                lead = self.division_leads[div_id]
                try:
                    dossier = future.result()
                    results[div_id] = dossier
                except Exception as exc:
                    err_msg = f"Division '{div_id}' execution error: {str(exc)[:200]}"
                    run_warnings.append(err_msg)
                    results[div_id] = DivisionDossier(
                        division_id=div_id,
                        lead_id=getattr(lead, "agent_id", f"{div_id}_lead"),
                        lead_name=getattr(lead, "agent_name", div_id),
                        ticker=ticker,
                        status="data_unavailable",
                        signal="unknown",
                        score=50.0,
                        confidence=0.0,
                        summary=err_msg,
                        warnings=[err_msg],
                    )
        # Keep deterministic canonical ordering
        ordered = {div_id: results[div_id] for div_id in div_ids if div_id in results}
        return ordered, run_warnings

    def _resolve_company_name(self, ticker: str, dossiers: Dict[str, DivisionDossier]) -> str:
        eq = dossiers.get("equity_research")
        if eq is not None:
            for sf in eq.specialist_findings:
                name = (sf.metrics or {}).get("company_name") or (sf.metrics or {}).get("short_name")
                if isinstance(name, str) and name.strip():
                    return name.strip()
        return ticker

    def _compute_conviction_score(
        self,
        dossiers: Dict[str, DivisionDossier],
        review: ReviewVerdict,
    ) -> int:
        weighted_sum = 0.0
        total_weight = 0.0
        for div_id, dossier in dossiers.items():
            if dossier.status == "data_unavailable":
                continue
            base_w = DIVISION_WEIGHTS.get(div_id, 0.2)
            eff_w = base_w * max(0.35, float(dossier.confidence or 0.5))
            weighted_sum += float(dossier.score) * eff_w
            total_weight += eff_w

        div_score = (weighted_sum / total_weight) if total_weight > 0 else 50.0
        blended = 0.85 * div_score + 0.15 * float(review.bull_probability_pct)
        score = int(round(max(0.0, min(100.0, blended))))
        if review.validation_status == "FACTUAL_ERROR":
            score = min(score, 50)
        return score

    def run_intelligence_brief(
        self,
        ticker: str,
        enabled_divisions: Optional[List[str]] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> ChiefIntelligenceReport:
        sym = str(ticker or "").strip().upper()
        if not sym:
            raise ValueError("Ticker symbol must be non-empty.")

        if enabled_divisions is None:
            target_divisions = list(DIVISION_ORDER)
        else:
            requested = [str(d).strip().lower() for d in enabled_divisions if str(d).strip()]
            unknown = [d for d in requested if d not in self.division_leads]
            if unknown:
                raise ValueError(f"Unknown division(s): {', '.join(unknown)}")
            target_divisions = [d for d in DIVISION_ORDER if d in requested]

        warnings: List[str] = []
        base_context = dict(context or {})

        # 1. Execute selected Divisions 1-4 in parallel
        dossiers, div_warnings = self._run_divisions_parallel(sym, target_divisions, context=base_context)
        warnings.extend(div_warnings)

        # 2. Freeze dossiers and run isolated Division 5 review
        frozen_dossiers = {k: v.model_copy(deep=True) for k, v in dossiers.items()}
        review = self.review_lead.run(sym, frozen_dossiers, context=base_context)

        # 3. Bounded Runtime Verification Loop
        verification_rounds = 0
        while (
            verification_rounds < self.max_verification_rounds
            and review.validation_status in ("IMPRECISION", "UNVERIFIED")
        ):
            raw_flagged = list(review.validation_finding.metrics.get("flagged_divisions") or [])
            flagged = [d for d in target_divisions if d in raw_flagged]
            if not flagged:
                break

            verification_rounds += 1
            retry_context = {
                **base_context,
                "verification_round": verification_rounds,
                "audit_feedback": list(review.escalation_reasons),
            }
            warnings.append(
                f"Verification round {verification_rounds} triggered for flagged division(s): {', '.join(flagged)}."
            )
            updated, retry_warnings = self._run_divisions_parallel(sym, flagged, context=retry_context)
            warnings.extend(retry_warnings)
            for div_id, new_dossier in updated.items():
                dossiers[div_id] = new_dossier

            frozen_dossiers = {k: v.model_copy(deep=True) for k, v in dossiers.items()}
            review = self.review_lead.run(sym, frozen_dossiers, context=retry_context)

        # Record verification loop execution count in provenance ledger
        self.ledger.record(
            tool="market_intelligence.chief.verification_loop",
            inputs={
                "ticker": sym,
                "max_verification_rounds": self.max_verification_rounds,
                "enabled_divisions": target_divisions,
            },
            output={
                "verification_rounds_executed": verification_rounds,
                "final_validation_status": review.validation_status,
                "approved_for_decision": review.approved_for_decision,
            },
            raw_value=verification_rounds,
            source="ChiefMarketIntelligenceOfficer",
            ticker=sym,
            source_tag="ANALYSIS",
            notes=f"verification_rounds_executed={verification_rounds}; final_status={review.validation_status}",
        )

        # 4. Aggregate final verdict, red flags, triggers, and ledger stats
        conviction_score = self._compute_conviction_score(frozen_dossiers, review)
        stance = _score_to_stance(
            conviction_score,
            validation_status=review.validation_status,
            approved=review.approved_for_decision,
        )
        company_name = self._resolve_company_name(sym, frozen_dossiers)

        all_red_flags = _dedupe(
            [rf for d in frozen_dossiers.values() for rf in (d.red_flags or [])]
            + list(review.unresolved_red_flags or [])
        )
        invalidation_triggers = _dedupe(
            list(review.bear_finding.metrics.get("invalidation_triggers") or [])
        )

        div_warnings_flat = [
            f"[{div_id}] {w}"
            for div_id, d in frozen_dossiers.items()
            for w in (d.warnings or [])
        ]
        all_warnings = _dedupe(warnings + div_warnings_flat)

        # Count active agents across the executed hierarchy (1 Chief + Div 1-4 leads/specialists + Div 5 1+3)
        active_agents = 1  # Chief
        for d in frozen_dossiers.values():
            active_agents += 1  # Division lead
            active_agents += len(d.specialist_findings)
        active_agents += 1 + len(self.review_lead.specialists)  # Review lead + 3 specialists

        ledger_entries_count = len(self.ledger.entries)
        ledger_integrity_ok = all(
            self.ledger.verify_entry_integrity(lid) for lid in list(self.ledger.entries.keys())
        )

        exec_summary: List[str] = [
            (
                f"{sym} ({company_name}) stance: **{stance}** "
                f"(Conviction Score: {conviction_score}/100 | "
                f"Bull {review.bull_probability_pct}% vs Bear {review.bear_probability_pct}%)."
            ),
            (
                f"Independent Review Gate: **{review.validation_status}** "
                f"(Approved for Decision: {review.approved_for_decision} | "
                f"Verification Rounds Executed: {verification_rounds})."
            ),
        ]
        for div_id, d in frozen_dossiers.items():
            if d.summary:
                exec_summary.append(f"{d.lead_name}: {d.signal.upper()} ({d.score:.1f}/100) — {d.summary}")
        if all_red_flags:
            exec_summary.append(f"Consolidated Red Flags: {len(all_red_flags)} active item(s) tracked.")

        return ChiefIntelligenceReport(
            run_id=self.ledger.run_id,
            ticker=sym,
            company_name=company_name,
            chief_id=self.agent_id,
            chief_name=self.agent_name,
            stance=stance,
            conviction_score=conviction_score,
            validation_status=review.validation_status,
            approved_for_decision=review.approved_for_decision,
            executive_summary=exec_summary,
            divisions=frozen_dossiers,
            review=review,
            invalidation_triggers=invalidation_triggers,
            all_red_flags=all_red_flags,
            active_agent_count=active_agents,
            total_registry_agents=len(get_agent_registry()),
            ledger_entries_count=ledger_entries_count,
            ledger_integrity_verified=ledger_integrity_ok,
            warnings=all_warnings,
        )

    def render_markdown(self, report: ChiefIntelligenceReport) -> str:
        """Render a clean institutional markdown dossier for a ChiefIntelligenceReport."""
        lines: List[str] = [
            f"# Market Intelligence Dossier: {report.ticker} ({report.company_name})",
            f"**Run ID:** `{report.run_id}` | **As Of:** `{report.as_of}`",
            f"**Chief Officer:** {report.chief_name} (`{report.chief_id}`)",
            "",
            "---",
            "",
            "## 1. Executive Verdict",
            f"- **Stance:** **{report.stance}**",
            f"- **Conviction Score:** **{report.conviction_score} / 100**",
            f"- **Bull vs. Bear Probability:** Bull **{report.review.bull_probability_pct}%** | Bear **{report.review.bear_probability_pct}%**",
            f"- **Validation Status:** **{report.validation_status}** (`approved_for_decision={report.approved_for_decision}`)",
            f"- **Active Agents:** {report.active_agent_count} / {report.total_registry_agents}",
            f"- **Provenance Ledger:** {report.ledger_entries_count} entries | Integrity Verified: `{report.ledger_integrity_verified}`",
            "",
            "### Executive Summary",
        ]
        for bullet in report.executive_summary:
            lines.append(f"- {bullet}")

        lines.extend(["", "---", "", "## 2. Research Divisions (Divisions 1–4)"])
        for div_id, dossier in report.divisions.items():
            lines.extend(
                [
                    "",
                    f"### {dossier.lead_name} (`{div_id}`)",
                    f"> **Status:** `{dossier.status}` | **Signal:** `{dossier.signal.upper()}` | "
                    f"**Score:** `{dossier.score:.1f}/100` | **Confidence:** `{dossier.confidence:.2f}`",
                    "",
                    dossier.summary or "_No division summary available._",
                    "",
                    "| Specialist | Status | Signal | Confidence | Ledger IDs | Summary |",
                    "| :--- | :--- | :--- | :--- | :--- | :--- |",
                ]
            )
            for sf in dossier.specialist_findings:
                lids = ", ".join(sf.ledger_ids[:3]) if sf.ledger_ids else "—"
                if len(sf.ledger_ids) > 3:
                    lids += f" (+{len(sf.ledger_ids) - 3})"
                clean_sum = str(sf.summary or "").replace("|", "/").replace("\n", " ").strip()[:160]
                lines.append(
                    f"| {sf.agent_name} | `{sf.status}` | `{sf.signal}` | {sf.confidence:.2f} | {lids} | {clean_sum} |"
                )
            if dossier.red_flags:
                lines.append("")
                lines.append("**Division Red Flags:**")
                for rf in dossier.red_flags:
                    lines.append(f"- {rf}")

        rv = report.review
        lines.extend(
            [
                "",
                "---",
                "",
                f"## 3. Independent Research Review (Division 5 — `{rv.lead_id}`)",
                f"> **Validation Status:** **{rv.validation_status}** | **Approved:** `{rv.approved_for_decision}` | "
                f"**Bull:** `{rv.bull_probability_pct}%` | **Bear:** `{rv.bear_probability_pct}%`",
                "",
                f"### Bull Case Analyst (`{rv.bull_finding.signal.upper()}`, conf `{rv.bull_finding.confidence:.2f}`)",
                rv.bull_finding.summary,
            ]
        )
        for kp in rv.bull_finding.key_points[:6]:
            lines.append(f"- {kp}")

        lines.extend(
            [
                "",
                f"### Bear Case Analyst (`{rv.bear_finding.signal.upper()}`, conf `{rv.bear_finding.confidence:.2f}`)",
                rv.bear_finding.summary,
            ]
        )
        for kp in rv.bear_finding.key_points[:6]:
            lines.append(f"- {kp}")

        lines.extend(
            [
                "",
                f"### Research Validation Analyst (`{rv.validation_status}`)",
                rv.validation_finding.summary,
            ]
        )
        for kp in rv.validation_finding.key_points:
            lines.append(f"- {kp}")

        if rv.escalation_reasons:
            lines.extend(["", "### Escalation Reasons"])
            for reason in rv.escalation_reasons:
                lines.append(f"- {reason}")

        lines.extend(["", "---", "", "## 4. Thesis Invalidation Triggers"])
        if report.invalidation_triggers:
            for trig in report.invalidation_triggers:
                lines.append(f"- {trig}")
        else:
            lines.append("_None specified._")

        lines.extend(["", "## 5. Consolidated Red Flags"])
        if report.all_red_flags:
            for rf in report.all_red_flags:
                lines.append(f"- {rf}")
        else:
            lines.append("_None._")

        if report.warnings:
            lines.extend(["", "## 6. Runtime Warnings"])
            for w in report.warnings[:20]:
                lines.append(f"- {w}")

        lines.extend(
            [
                "",
                "---",
                "*Generated by Chief Market Intelligence Officer. All numeric claims anchored in Provenance Ledger.*",
            ]
        )
        return "\n".join(lines)
