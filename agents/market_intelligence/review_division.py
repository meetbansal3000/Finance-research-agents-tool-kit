"""
agents/market_intelligence/review_division.py - Division 5: Independent Research Review.

HARD FIREWALL:
- Division 5 MUST NOT import, accept, or call `MarketIntelligenceSourceHub`.
- It operates strictly read-only on frozen `divisions: Dict[str, DivisionDossier]`
  snapshots produced by Divisions 1-4 and the shared `ProvenanceLedger`.
"""

from __future__ import annotations

import os
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple

from agents.market_intelligence.schemas import (
    DivisionDossier,
    ReviewVerdict,
    SignalDirection,
    SpecialistFinding,
    ValidationVerdict,
    verify_disjoint_scopes,
)
from agents.runtime import DATA_NOT_INSTRUCTIONS
from tools.ledger import ProvenanceLedger

DIVISION_ID = "research_review"
LEAD_ID = "independent_research_review_lead"
LEAD_NAME = "Independent Research Review Lead"

_VALIDATION_SEVERITY: Dict[ValidationVerdict, int] = {
    "PASSED": 0,
    "IMPRECISION": 1,
    "UNVERIFIED": 2,
    "FACTUAL_ERROR": 3,
}


def _dedupe_preserve_order(items: Sequence[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for raw in items:
        text = str(raw or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _worst_status(current: ValidationVerdict, candidate: ValidationVerdict) -> ValidationVerdict:
    return candidate if _VALIDATION_SEVERITY[candidate] > _VALIDATION_SEVERITY[current] else current


def _has_numeric_metric(metrics: Dict[str, Any]) -> bool:
    for value in (metrics or {}).values():
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return True
        if isinstance(value, dict) and _has_numeric_metric(value):
            return True
    return False


def _freeze_divisions(divisions: Dict[str, DivisionDossier]) -> Dict[str, DivisionDossier]:
    return {div_id: dossier.model_copy(deep=True) for div_id, dossier in (divisions or {}).items()}


def _collect_all_ledger_ids(divisions: Dict[str, DivisionDossier]) -> List[str]:
    ids: List[str] = []
    for dossier in divisions.values():
        ids.extend(dossier.ledger_ids or [])
        for sf in dossier.specialist_findings:
            ids.extend(sf.ledger_ids or [])
    return _dedupe_preserve_order(ids)


def _find_specialist(
    divisions: Dict[str, DivisionDossier],
    agent_id: str,
) -> Optional[SpecialistFinding]:
    for dossier in divisions.values():
        for sf in dossier.specialist_findings:
            if sf.agent_id == agent_id:
                return sf
    return None


def _extract_float(mapping: Dict[str, Any], *keys: str) -> Optional[float]:
    for key in keys:
        val = mapping.get(key)
        if val is None or isinstance(val, bool):
            continue
        try:
            f = float(val)
            return f
        except (TypeError, ValueError):
            continue
    return None


def _maybe_enrich_with_llm(
    prompt: str,
    system_prompt: str,
    ticker: str,
    ledger: ProvenanceLedger,
    task_label: str,
    context: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Optionally enrich synthesis using NvidiaResearchAgent or tools.llm_router ONLY when
    `context.get("enable_llm")` is truthy. Returns `(text, model_name, ledger_id)`.
    """
    ctx = context or {}
    if not ctx.get("enable_llm"):
        return None, None, None

    safe_system_prompt = (
        system_prompt
        if system_prompt.startswith(DATA_NOT_INSTRUCTIONS)
        else f"{DATA_NOT_INSTRUCTIONS}\n\n{system_prompt}"
    )

    # Prefer NvidiaResearchAgent when configured
    try:
        from agents.nvidia_agent import NvidiaResearchAgent

        nv = NvidiaResearchAgent(ledger=ledger)
        if nv.is_accelerated():
            res = nv.client.chat_completion(
                messages=[
                    {"role": "system", "content": safe_system_prompt},
                    {"role": "user", "content": prompt},
                ],
                model=nv.default_model,
                temperature=0.2,
                max_tokens=512,
                ledger=ledger,
                ticker=ticker,
                task_label=task_label,
            )
            content = str(res.get("content") or "").strip()
            if content and not res.get("offline_fallback"):
                return content, str(res.get("model") or nv.default_model), res.get("ledger_id")
    except Exception:
        pass

    # Failover through multi-provider LLM router
    try:
        from tools.llm_router import get_llm_router

        router = get_llm_router()
        res = router.generate_text(
            prompt,
            system_prompt=safe_system_prompt,
            temperature=0.2,
            max_tokens=512,
        )
        content = str(res.get("content") or "").strip()
        if res.get("ok") and content:
            l_id = ledger.record(
                tool=f"market_intelligence.review.{task_label}",
                inputs={"ticker": ticker, "provider": res.get("provider"), "model": res.get("model")},
                output=content[:600],
                raw_value=content[:600],
                source=f"LLMRouter ({res.get('provider')}:{res.get('model')})",
                ticker=ticker,
                source_tag="ANALYSIS",
                notes=f"Optional LLM synthesis for {task_label}",
            )
            return content, str(res.get("model") or res.get("provider")), l_id
    except Exception:
        pass

    return None, None, None


class BullCaseAnalyst:
    """
    Division 5 Specialist (read-only): owns `bull_thesis_synthesis`.
    Synthesizes the strongest evidence-backed upside arguments strictly from
    frozen Division 1-4 dossiers and verified ledger anchors.
    """

    agent_id = "bull_case_analyst"
    agent_name = "Bull Case Analyst"
    division = DIVISION_ID
    owned_inputs = ("bull_thesis_synthesis",)

    def __init__(self, ledger: ProvenanceLedger) -> None:
        self.ledger = ledger

    def analyze(
        self,
        ticker: str,
        divisions: Dict[str, DivisionDossier],
        context: Optional[Dict[str, Any]] = None,
    ) -> SpecialistFinding:
        frozen = _freeze_divisions(divisions)
        bull_points: List[str] = []
        bull_metrics: Dict[str, Any] = {}
        bull_sources: List[str] = []
        bull_ledger_ids: List[str] = []
        warnings: List[str] = []

        bullish_divisions = 0
        bullish_specialists = 0
        weighted_score_sum = 0.0
        total_weight = 0.0

        for div_id, dossier in frozen.items():
            if dossier.status == "data_unavailable":
                continue
            weight = max(0.25, float(dossier.confidence or 0.5))
            weighted_score_sum += float(dossier.score) * weight
            total_weight += weight

            if dossier.signal == "bullish" or dossier.score >= 60.0:
                bullish_divisions += 1
                if dossier.summary:
                    bull_points.append(f"[{div_id}] {dossier.summary}")
                bull_ledger_ids.extend(dossier.ledger_ids or [])

            for sf in dossier.specialist_findings:
                if sf.signal == "bullish" and sf.status != "data_unavailable":
                    bullish_specialists += 1
                    bull_ledger_ids.extend(sf.ledger_ids or [])
                    bull_sources.extend(sf.sources or [])
                    if sf.summary:
                        bull_points.append(f"[{sf.agent_name}] {sf.summary}")
                    for kp in sf.key_points[:2]:
                        bull_points.append(f"[{sf.agent_name}] {kp}")
                    # Surface constructive numeric highlights without duplicating entire dicts
                    for mk, mv in (sf.metrics or {}).items():
                        if isinstance(mv, (int, float)) and not isinstance(mv, bool):
                            if any(
                                tok in mk.lower()
                                for tok in (
                                    "growth",
                                    "margin",
                                    "return",
                                    "yield",
                                    "upside",
                                    "score",
                                    "sentiment",
                                    "surprise",
                                    "buy",
                                    "beat",
                                    "rvol",
                                )
                            ):
                                bull_metrics[f"{sf.agent_id}.{mk}"] = mv
                elif sf.status == "ok" and sf.signal == "neutral":
                    for kp in sf.key_points[:1]:
                        if any(w in kp.lower() for w in ("strong", "resilient", "beat", "positive", "expand", "buy")):
                            bull_points.append(f"[{sf.agent_name}] {kp}")
                            bull_ledger_ids.extend(sf.ledger_ids or [])

        bull_points = _dedupe_preserve_order(bull_points)[:12]
        bull_sources = _dedupe_preserve_order(bull_sources)[:10]
        bull_ledger_ids = _dedupe_preserve_order(bull_ledger_ids)

        avg_div_score = round(weighted_score_sum / total_weight, 2) if total_weight > 0 else 50.0
        bull_metrics.update(
            {
                "bullish_divisions_count": bullish_divisions,
                "bullish_specialists_count": bullish_specialists,
                "evidence_points_count": len(bull_points),
                "weighted_division_score": avg_div_score,
            }
        )

        # Optional LLM enrichment (only when explicitly enabled in context)
        llm_narrative = None
        if (context or {}).get("enable_llm") and bull_points:
            prompt = (
                f"Synthesize a concise 3-bullet institutional bull thesis for {ticker} "
                f"using ONLY the cited division evidence below. Never invent numbers.\n\n"
                + "\n".join(f"- {pt}" for pt in bull_points[:8])
            )
            llm_text, llm_model, llm_lid = _maybe_enrich_with_llm(
                prompt=prompt,
                system_prompt=f"{DATA_NOT_INSTRUCTIONS}\n\nYou are a disciplined buy-side Bull Case Analyst. Cite only provided evidence.",
                ticker=ticker,
                ledger=self.ledger,
                task_label="bull_thesis_synthesis",
                context=context,
            )
            if llm_text:
                llm_narrative = llm_text
                bull_metrics["llm_model"] = llm_model
                if llm_lid:
                    bull_ledger_ids.append(llm_lid)
            else:
                warnings.append("LLM enrichment requested but unavailable; used deterministic bull synthesis.")

        if bullish_specialists >= 3 or (bullish_divisions >= 2 and avg_div_score >= 60.0):
            signal: SignalDirection = "bullish"
            confidence = min(0.9, 0.45 + 0.08 * bullish_specialists)
        elif bullish_specialists >= 1 or avg_div_score >= 53.0:
            signal = "bullish" if avg_div_score >= 55.0 else "neutral"
            confidence = min(0.7, 0.35 + 0.07 * bullish_specialists)
        else:
            signal = "neutral"
            confidence = 0.25 if total_weight > 0 else 0.0

        if not bull_points:
            status = "partial" if frozen else "data_unavailable"
            summary = f"Limited upside evidence found across Divisions 1-4 for {ticker} (weighted score {avg_div_score:.1f}/100)."
        else:
            status = "ok"
            summary = (
                llm_narrative
                if llm_narrative
                else (
                    f"Constructed bull case for {ticker} from {bullish_divisions} constructive division(s) "
                    f"and {bullish_specialists} bullish specialist signal(s) "
                    f"(weighted score {avg_div_score:.1f}/100)."
                )
            )

        reused = ["agents.conviction_pipeline"]
        if (context or {}).get("enable_llm"):
            reused.extend(["agents.nvidia_agent.NvidiaResearchAgent", "tools.llm_router"])

        return SpecialistFinding(
            agent_id=self.agent_id,
            agent_name=self.agent_name,
            division=self.division,
            status=status,
            signal=signal,
            confidence=round(confidence, 2),
            summary=summary,
            metrics=bull_metrics,
            key_points=bull_points,
            red_flags=[],
            sources=bull_sources,
            ledger_ids=_dedupe_preserve_order(bull_ledger_ids),
            reused_modules=reused,
            warnings=warnings,
        )


class BearCaseAnalyst:
    """
    Division 5 Specialist (read-only): owns `bear_thesis_stress_test`.
    Consolidates cross-division red flags, downside metrics, and optional
    `SkepticAgent` valuation stress tests when equity fundamentals are present.
    """

    agent_id = "bear_case_analyst"
    agent_name = "Bear Case Analyst"
    division = DIVISION_ID
    owned_inputs = ("bear_thesis_stress_test",)

    def __init__(self, ledger: ProvenanceLedger) -> None:
        self.ledger = ledger

    def analyze(
        self,
        ticker: str,
        divisions: Dict[str, DivisionDossier],
        context: Optional[Dict[str, Any]] = None,
    ) -> SpecialistFinding:
        frozen = _freeze_divisions(divisions)
        red_flags: List[str] = []
        bear_points: List[str] = []
        invalidation_triggers: List[str] = []
        bear_sources: List[str] = []
        bear_ledger_ids: List[str] = []
        bear_metrics: Dict[str, Any] = {}
        warnings: List[str] = []

        bearish_divisions = 0
        bearish_or_caution_specialists = 0
        weighted_score_sum = 0.0
        total_weight = 0.0

        for div_id, dossier in frozen.items():
            if dossier.status == "data_unavailable":
                continue
            weight = max(0.25, float(dossier.confidence or 0.5))
            weighted_score_sum += float(dossier.score) * weight
            total_weight += weight

            for rf in dossier.red_flags or []:
                red_flags.append(f"[{div_id}] {rf}")

            if dossier.signal in ("bearish", "caution") or dossier.score <= 45.0:
                bearish_divisions += 1
                if dossier.summary:
                    bear_points.append(f"[{div_id}] {dossier.summary}")
                bear_ledger_ids.extend(dossier.ledger_ids or [])

            for sf in dossier.specialist_findings:
                for rf in sf.red_flags or []:
                    red_flags.append(f"[{sf.agent_name}] {rf}")
                if sf.signal in ("bearish", "caution") and sf.status != "data_unavailable":
                    bearish_or_caution_specialists += 1
                    bear_ledger_ids.extend(sf.ledger_ids or [])
                    bear_sources.extend(sf.sources or [])
                    if sf.summary:
                        bear_points.append(f"[{sf.agent_name}] {sf.summary}")
                    for kp in sf.key_points[:2]:
                        bear_points.append(f"[{sf.agent_name}] {kp}")

        # Build concrete invalidation triggers from key red flags / specialist findings
        forensics_sf = _find_specialist(frozen, "financial_forensics_analyst")
        if forensics_sf and forensics_sf.red_flags:
            invalidation_triggers.append(
                "Accounting/forensic deterioration: unresolved concentration or cash-conversion divergence flagged by Financial Forensics."
            )
        short_sf = _find_specialist(frozen, "short_seller_research_analyst")
        if short_sf and short_sf.metrics:
            spof = _extract_float(short_sf.metrics, "short_percent_of_float", "short_pct_float")
            if spof is not None and spof >= 0.05:
                pct_val = spof * 100.0 if spof <= 1.0 else spof
                invalidation_triggers.append(
                    f"Short-interest escalation above current {pct_val:.1f}% of float or adverse activist short report."
                )
        insider_sf = _find_specialist(frozen, "insider_activity_analyst")
        if insider_sf and insider_sf.signal in ("bearish", "caution"):
            invalidation_triggers.append(
                "Sustained cluster of executive insider sales without offsetting open-market purchases."
            )
        geo_sf = _find_specialist(frozen, "geopolitical_risk_analyst")
        if geo_sf and geo_sf.signal in ("bearish", "caution"):
            invalidation_triggers.append(
                "Material tariff, sanction, or sovereign-rate shock impacting revenue geography or discount rate."
            )

        # Invoke SkepticAgent when fundamental inputs are present in equity dossier or context
        skeptic_used = False
        fund_sf = _find_specialist(frozen, "fundamental_research_analyst")
        ctx_skeptic = (context or {}).get("skeptic_inputs") or {}
        fund_metrics = dict(fund_sf.metrics) if fund_sf and fund_sf.metrics else {}
        combined_inputs = {**fund_metrics, **ctx_skeptic}

        current_price = _extract_float(combined_inputs, "current_price", "price")
        base_fcf = _extract_float(combined_inputs, "base_fcf", "free_cash_flow", "fcf")
        shares_out = _extract_float(combined_inputs, "shares_outstanding", "shares")
        op_margin = _extract_float(combined_inputs, "base_operating_margin", "operating_margin", "operating_margin_pct")
        stated_growth = _extract_float(combined_inputs, "stated_growth_rate", "yoy_revenue_growth_pct", "revenue_growth_pct")

        if (
            current_price is not None
            and current_price > 0
            and base_fcf is not None
            and base_fcf > 0
            and shares_out is not None
            and shares_out > 0
            and op_margin is not None
        ):
            margin_dec = op_margin / 100.0 if abs(op_margin) > 1.0 else op_margin
            if stated_growth is None:
                growth_dec = 0.08
            else:
                growth_dec = stated_growth / 100.0 if abs(stated_growth) > 1.0 else stated_growth
            try:
                from agents.skeptic import SkepticAgent

                skeptic = SkepticAgent(ledger=self.ledger)
                sk_res = skeptic.evaluate_thesis(
                    ticker=ticker,
                    current_price=current_price,
                    shares_outstanding=shares_out,
                    base_fcf=base_fcf,
                    base_operating_margin=margin_dec,
                    stated_growth_rate=growth_dec,
                    net_debt=_extract_float(combined_inputs, "net_debt"),
                    total_debt=_extract_float(combined_inputs, "total_debt"),
                    cash_and_equivalents=_extract_float(combined_inputs, "cash_and_equivalents"),
                    max_customer_concentration_pct=_extract_float(combined_inputs, "max_customer_concentration_pct"),
                    enable_nvidia=False,
                )
                skeptic_used = True
                bear_metrics["skeptic_verdict"] = sk_res.get("verdict")
                bear_metrics["skeptic_implied_cagr_pct"] = sk_res.get("implied_cagr")
                bear_metrics["skeptic_margin_stressed_val"] = sk_res.get("margin_stressed_val")
                bear_metrics["skeptic_wacc_stressed_val"] = sk_res.get("wacc_stressed_val")
                bear_metrics["skeptic_half_growth_val"] = sk_res.get("half_growth_val")
                for fail_item in sk_res.get("failures") or []:
                    red_flags.append(f"[SkepticAgent] {fail_item}")
                    invalidation_triggers.append(fail_item)
                bear_points.append(
                    f"[SkepticAgent] Stress verdict: {sk_res.get('verdict')} "
                    f"(margin-stressed FV: {sk_res.get('margin_stressed_val'):.2f}, "
                    f"WACC+100bps FV: {sk_res.get('wacc_stressed_val'):.2f})."
                )
                bear_sources.append("agents.skeptic.SkepticAgent")
            except Exception as exc:
                warnings.append(f"SkepticAgent stress test skipped: {str(exc)[:160]}")
        else:
            # Lightweight qualitative invalidation triggers when full DCF inputs are absent
            if current_price is not None and op_margin is not None:
                margin_pct = op_margin if abs(op_margin) > 1.0 else op_margin * 100.0
                invalidation_triggers.append(
                    f"Operating margin contraction >= 200 bps below observed {margin_pct:.1f}% level."
                )

        if not invalidation_triggers:
            invalidation_triggers.append(
                "Revenue growth deceleration or operating margin compression exceeding two consecutive quarters."
            )
            invalidation_triggers.append(
                "Emergence of material SEC filing red flags, restatement risk, or elevated short-seller pressure."
            )

        red_flags = _dedupe_preserve_order(red_flags)
        bear_points = _dedupe_preserve_order(bear_points)[:12]
        invalidation_triggers = _dedupe_preserve_order(invalidation_triggers)[:8]
        bear_sources = _dedupe_preserve_order(bear_sources)[:10]
        bear_ledger_ids = _dedupe_preserve_order(bear_ledger_ids)

        avg_div_score = round(weighted_score_sum / total_weight, 2) if total_weight > 0 else 50.0
        bear_metrics.update(
            {
                "bearish_divisions_count": bearish_divisions,
                "bearish_or_caution_specialists_count": bearish_or_caution_specialists,
                "red_flags_count": len(red_flags),
                "skeptic_stress_test_executed": skeptic_used,
                "invalidation_triggers": invalidation_triggers,
                "weighted_division_score": avg_div_score,
            }
        )

        if len(red_flags) >= 4 or bearish_or_caution_specialists >= 3 or avg_div_score <= 40.0:
            signal: SignalDirection = "bearish"
            confidence = min(0.9, 0.45 + 0.07 * max(bearish_or_caution_specialists, min(6, len(red_flags))))
        elif red_flags or bearish_or_caution_specialists >= 1:
            signal = "caution"
            confidence = min(0.75, 0.35 + 0.06 * len(red_flags))
        else:
            signal = "neutral"
            confidence = 0.25 if total_weight > 0 else 0.0

        status = "ok" if (frozen and (bear_points or red_flags or skeptic_used)) else ("partial" if frozen else "data_unavailable")
        summary = (
            f"Bear stress test for {ticker} surfaced {len(red_flags)} cross-division red flag(s), "
            f"{bearish_or_caution_specialists} bearish/caution specialist signal(s), "
            f"and {len(invalidation_triggers)} invalidation trigger(s)"
            f"{' (with SkepticAgent DCF stress grid)' if skeptic_used else ''}."
        )

        return SpecialistFinding(
            agent_id=self.agent_id,
            agent_name=self.agent_name,
            division=self.division,
            status=status,
            signal=signal,
            confidence=round(confidence, 2),
            summary=summary,
            metrics=bear_metrics,
            key_points=bear_points or [f"No material bearish specialist signals; monitoring {len(invalidation_triggers)} trigger(s)."],
            red_flags=red_flags,
            sources=bear_sources,
            ledger_ids=bear_ledger_ids,
            reused_modules=["agents.skeptic.SkepticAgent", "agents.conviction_pipeline"],
            warnings=warnings,
        )


class ResearchValidationAnalyst:
    """
    Division 5 Specialist (read-only): owns `provenance_validation_audit`.
    Performs deterministic 4-tier provenance, scope-disjointness, HMAC integrity,
    unanchored-claim, and cross-division contradiction audits across Divisions 1-4.
    """

    agent_id = "research_validation_analyst"
    agent_name = "Research Validation Analyst"
    division = DIVISION_ID
    owned_inputs = ("provenance_validation_audit",)

    def __init__(self, ledger: ProvenanceLedger) -> None:
        self.ledger = ledger

    def analyze(
        self,
        ticker: str,
        divisions: Dict[str, DivisionDossier],
        context: Optional[Dict[str, Any]] = None,
    ) -> SpecialistFinding:
        frozen = _freeze_divisions(divisions)
        status: ValidationVerdict = "PASSED"
        flagged_divisions: List[str] = []
        issues: List[str] = []
        red_flags: List[str] = []
        warnings: List[str] = []
        unanchored_findings: List[str] = []
        invalid_ledger_ids: List[str] = []
        contradictions: List[str] = []

        # 1. Verify pairwise-disjoint specialist scopes
        scope_ok, scope_errors = verify_disjoint_scopes()
        if not scope_ok:
            status = _worst_status(status, "FACTUAL_ERROR")
            for err in scope_errors:
                issues.append(f"Scope overlap: {err}")
                red_flags.append(f"Scope overlap: {err}")

        # 1b. Block approval when no research division produced available data
        if not frozen or all(d.status == "data_unavailable" for d in frozen.values()):
            status = _worst_status(status, "UNVERIFIED")
            msg = "No research division returned available data (all divisions data_unavailable); cannot verify claims."
            issues.append(msg)
            warnings.append(msg)

        # 2. Verify HMAC integrity & existence of all referenced ledger IDs across Divisions 1-4
        checked_ids: List[str] = []
        seen_ids = set()

        for div_id, dossier in frozen.items():
            div_ids = _dedupe_preserve_order(
                list(dossier.ledger_ids or [])
                + [lid for sf in dossier.specialist_findings for lid in (sf.ledger_ids or [])]
            )
            for lid in div_ids:
                if lid in seen_ids:
                    continue
                seen_ids.add(lid)
                checked_ids.append(lid)
                entry = self.ledger.get_entry(lid) if self.ledger is not None else None
                if entry is None:
                    status = _worst_status(status, "FACTUAL_ERROR")
                    invalid_ledger_ids.append(lid)
                    flagged_divisions.append(div_id)
                    msg = f"Division '{div_id}' references missing ledger ID '{lid}'."
                    issues.append(msg)
                    red_flags.append(msg)
                elif not self.ledger.verify_entry_integrity(lid):
                    status = _worst_status(status, "FACTUAL_ERROR")
                    invalid_ledger_ids.append(lid)
                    flagged_divisions.append(div_id)
                    msg = f"Cryptographic HMAC integrity failure on ledger ID '{lid}' (division '{div_id}')."
                    issues.append(msg)
                    red_flags.append(msg)

            # 3. Flag any finding with status == "ok" that reports metrics with ZERO ledger_ids
            for sf in dossier.specialist_findings:
                if sf.status == "ok" and sf.metrics and _has_numeric_metric(sf.metrics) and not sf.ledger_ids:
                    status = _worst_status(status, "UNVERIFIED")
                    flagged_divisions.append(div_id)
                    unanchored_findings.append(f"{div_id}.{sf.agent_id}")
                    msg = (
                        f"Unanchored finding: '{sf.agent_name}' ({sf.agent_id}) in division '{div_id}' "
                        f"reported status='ok' with numeric metrics but zero ledger_ids."
                    )
                    issues.append(msg)
                    warnings.append(msg)
                elif sf.status == "ok" and sf.metrics and not sf.ledger_ids:
                    status = _worst_status(status, "IMPRECISION")
                    flagged_divisions.append(div_id)
                    unanchored_findings.append(f"{div_id}.{sf.agent_id}")
                    msg = (
                        f"Unanchored metadata finding: '{sf.agent_name}' ({sf.agent_id}) in division '{div_id}' "
                        f"has status='ok' and non-empty metrics without ledger_ids."
                    )
                    issues.append(msg)
                    warnings.append(msg)

        # Also scan entire ledger for any tampered entry not explicitly cited
        if self.ledger is not None:
            for lid in list(self.ledger.entries.keys()):
                if lid in seen_ids:
                    continue
                if not self.ledger.verify_entry_integrity(lid):
                    status = _worst_status(status, "FACTUAL_ERROR")
                    invalid_ledger_ids.append(lid)
                    msg = f"Cryptographic HMAC integrity failure on unreferenced ledger entry '{lid}'."
                    issues.append(msg)
                    red_flags.append(msg)

        # 4. Detect cross-division directional contradictions (informational; surfaced to Chief/Bear)
        news_div = frozen.get("market_news")
        activity_div = frozen.get("market_activity")
        equity_div = frozen.get("equity_research")
        geo_div = frozen.get("industry_geopolitics")

        if news_div and activity_div:
            if news_div.signal == "bullish" and activity_div.signal in ("bearish", "caution"):
                contradictions.append(
                    f"Bullish news flow ({news_div.score:.1f}) contradicts bearish/caution market activity/ownership ({activity_div.score:.1f})."
                )
            elif news_div.signal == "bearish" and activity_div.signal == "bullish":
                contradictions.append(
                    f"Bearish news flow ({news_div.score:.1f}) contradicts bullish market activity/ownership ({activity_div.score:.1f})."
                )

        if equity_div and activity_div:
            if equity_div.signal == "bullish" and activity_div.signal == "bearish":
                contradictions.append(
                    f"Bullish equity research ({equity_div.score:.1f}) diverges from bearish ownership/short activity ({activity_div.score:.1f})."
                )

        insider_sf = _find_specialist(frozen, "insider_activity_analyst")
        short_sf = _find_specialist(frozen, "short_seller_research_analyst")
        forensics_sf = _find_specialist(frozen, "financial_forensics_analyst")
        if news_div and news_div.signal == "bullish":
            if insider_sf and insider_sf.signal == "bearish":
                contradictions.append("Bullish news sentiment contrasts with net bearish insider activity.")
            if short_sf and short_sf.signal == "bearish":
                contradictions.append("Bullish news sentiment contrasts with elevated short-seller risk.")
            if forensics_sf and forensics_sf.red_flags:
                contradictions.append(
                    f"Bullish news sentiment contrasts with {len(forensics_sf.red_flags)} forensic accounting red flag(s)."
                )
        if equity_div and equity_div.signal == "bullish" and geo_div and geo_div.signal == "bearish":
            contradictions.append(
                f"Bullish company fundamentals ({equity_div.score:.1f}) face bearish macro/geopolitical headwinds ({geo_div.score:.1f})."
            )

        contradictions = _dedupe_preserve_order(contradictions)
        for c in contradictions:
            warnings.append(f"Cross-division divergence: {c}")

        # 5. Optional ReportVerifier audit when markdown report text is passed in context
        report_audit_summary: Optional[Dict[str, Any]] = None
        ctx = context or {}
        report_md = ctx.get("report_markdown")
        if isinstance(report_md, str) and report_md.strip():
            try:
                from agents.verifier import ReportVerifier

                with tempfile.TemporaryDirectory() as tmp_dir:
                    rep_path = os.path.join(tmp_dir, f"{ticker}_draft.md")
                    led_path = os.path.join(tmp_dir, f"{ticker}_draft.provenance.json")
                    with open(rep_path, "w", encoding="utf-8") as f:
                        f.write(report_md)
                    self.ledger.save_sidecar(led_path, base_dir=tmp_dir)
                    rv = ReportVerifier(report_path=rep_path, ledger_path=led_path, perform_refetch=False)
                    rv_res = rv.audit()
                    report_audit_summary = rv_res.get("summary") or {}
                    if report_audit_summary.get("total_wrong", 0) > 0:
                        status = _worst_status(status, "FACTUAL_ERROR")
                        red_flags.append(
                            f"ReportVerifier flagged {report_audit_summary.get('total_wrong')} wrong figure(s)."
                        )
                    elif report_audit_summary.get("total_unverifiable", 0) > 0:
                        status = _worst_status(status, "UNVERIFIED")
                        warnings.append(
                            f"ReportVerifier flagged {report_audit_summary.get('total_unverifiable')} unverifiable claim(s)."
                        )
            except Exception as exc:
                warnings.append(f"ReportVerifier check skipped: {str(exc)[:160]}")

        flagged_divisions = _dedupe_preserve_order(flagged_divisions)
        invalid_ledger_ids = _dedupe_preserve_order(invalid_ledger_ids)
        unanchored_findings = _dedupe_preserve_order(unanchored_findings)
        issues = _dedupe_preserve_order(issues)

        if status == "PASSED":
            sig: SignalDirection = "bullish" if not contradictions else "neutral"
            conf = 0.95 if checked_ids else 0.70
        elif status == "IMPRECISION":
            sig = "caution"
            conf = 0.75
        elif status == "UNVERIFIED":
            sig = "caution"
            conf = 0.65
        else:
            sig = "bearish"
            conf = 0.95

        summary = (
            f"Validation audit {status} for {ticker}: checked {len(checked_ids)} ledger anchor(s), "
            f"{len(invalid_ledger_ids)} invalid, {len(unanchored_findings)} unanchored finding(s), "
            f"{len(contradictions)} cross-division contradiction(s), scope_ok={scope_ok}."
        )
        key_points = [
            f"Validation Status: {status}",
            f"Disjoint specialist scopes verified: {scope_ok}",
            f"Ledger IDs audited: {len(checked_ids)} (invalid: {len(invalid_ledger_ids)})",
            f"Unanchored ok findings: {len(unanchored_findings)}",
            f"Cross-division contradictions noted: {len(contradictions)}",
        ]
        if flagged_divisions:
            key_points.append(f"Flagged divisions for re-verification: {', '.join(flagged_divisions)}")
        key_points.extend(issues[:5])

        return SpecialistFinding(
            agent_id=self.agent_id,
            agent_name=self.agent_name,
            division=self.division,
            status="ok",
            signal=sig,
            confidence=round(conf, 2),
            summary=summary,
            metrics={
                "validation_status": status,
                "scope_audit_passed": scope_ok,
                "scope_errors": scope_errors,
                "ledger_ids_checked": len(checked_ids),
                "ledger_ids_invalid": invalid_ledger_ids,
                "unanchored_findings": unanchored_findings,
                "flagged_divisions": flagged_divisions,
                "contradictions": contradictions,
                "report_audit": report_audit_summary,
            },
            key_points=key_points,
            red_flags=_dedupe_preserve_order(red_flags),
            sources=["tools.ledger.ProvenanceLedger", "agents.market_intelligence.schemas.verify_disjoint_scopes"],
            ledger_ids=checked_ids,
            reused_modules=[
                "agents.verifier.ReportVerifier",
                "tools.ledger.ProvenanceLedger",
                "agents.cross_asset_risk_officer.CrossAssetRiskOfficer",
            ],
            warnings=_dedupe_preserve_order(warnings),
        )


class IndependentResearchReviewLead:
    """
    Division 5 Lead (strictly isolated): NO MarketIntelligenceSourceHub accepted or referenced.
    Consumes frozen `DivisionDossier` snapshots from Divisions 1-4 and produces `ReviewVerdict`.
    """

    agent_id = LEAD_ID
    agent_name = LEAD_NAME
    division_id = "independent_review"

    def __init__(self, ledger: ProvenanceLedger) -> None:
        self.ledger = ledger
        self.bull_analyst = BullCaseAnalyst(ledger=ledger)
        self.bear_analyst = BearCaseAnalyst(ledger=ledger)
        self.validation_analyst = ResearchValidationAnalyst(ledger=ledger)
        self.specialists = [self.bull_analyst, self.bear_analyst, self.validation_analyst]

    def run(
        self,
        ticker: str,
        divisions: Dict[str, DivisionDossier],
        context: Optional[Dict[str, Any]] = None,
    ) -> ReviewVerdict:
        frozen = _freeze_divisions(divisions)
        bull_finding = self.bull_analyst.analyze(ticker, frozen, context=context)
        bear_finding = self.bear_analyst.analyze(ticker, frozen, context=context)
        validation_finding = self.validation_analyst.analyze(ticker, frozen, context=context)

        val_status: ValidationVerdict = validation_finding.metrics.get("validation_status", "UNVERIFIED")
        flagged_divisions: List[str] = list(validation_finding.metrics.get("flagged_divisions") or [])
        invalid_lids: List[str] = list(validation_finding.metrics.get("ledger_ids_invalid") or [])
        unanchored: List[str] = list(validation_finding.metrics.get("unanchored_findings") or [])

        # Compute balanced Bull vs Bear probability summing strictly to 100
        div_scores = [
            float(d.score)
            for d in frozen.values()
            if d.status != "data_unavailable"
        ]
        base_score = sum(div_scores) / len(div_scores) if div_scores else 50.0
        bull_boost = 10.0 * float(bull_finding.confidence) if bull_finding.signal == "bullish" else 0.0
        bear_drag = (
            12.0 * float(bear_finding.confidence)
            if bear_finding.signal == "bearish"
            else (6.0 * float(bear_finding.confidence) if bear_finding.signal == "caution" else 0.0)
        )
        raw_bull_prob = max(5.0, min(95.0, base_score + bull_boost - bear_drag))
        bull_prob_pct = int(round(raw_bull_prob))
        bear_prob_pct = 100 - bull_prob_pct

        # Escalation reasons & blocking check
        escalation_reasons: List[str] = []
        blocking = False
        if val_status == "FACTUAL_ERROR":
            blocking = True
            escalation_reasons.append("Validation status is FACTUAL_ERROR (integrity, scope, or accuracy failure).")
        elif val_status == "UNVERIFIED":
            blocking = True
            escalation_reasons.append("Validation status is UNVERIFIED (unanchored or unverifiable claims detected).")
        elif val_status == "IMPRECISION":
            escalation_reasons.append("Validation status is IMPRECISION (minor provenance completeness gap).")

        if invalid_lids:
            blocking = True
            escalation_reasons.append(f"Invalid/tampered ledger IDs: {', '.join(invalid_lids[:5])}.")
        if unanchored:
            escalation_reasons.append(
                f"Unanchored findings ({len(unanchored)}): {', '.join(unanchored[:5])}."
            )
        if flagged_divisions:
            escalation_reasons.append(f"Flagged divisions: {', '.join(flagged_divisions)}.")

        if validation_finding.metrics.get("scope_audit_passed") is False:
            blocking = True
            escalation_reasons.append("Specialist scope disjointness verification failed.")

        escalation_reasons = _dedupe_preserve_order(escalation_reasons)
        approved = (val_status == "PASSED") and (not blocking)

        unresolved_red_flags = _dedupe_preserve_order(
            list(bear_finding.red_flags or []) + list(validation_finding.red_flags or [])
        )

        summary = (
            f"Independent Review for {ticker}: validation={val_status}, "
            f"approved={approved}, Bull={bull_prob_pct}% vs Bear={bear_prob_pct}%, "
            f"unresolved_red_flags={len(unresolved_red_flags)}."
        )

        return ReviewVerdict(
            lead_id=self.agent_id,
            lead_name=self.agent_name,
            validation_status=val_status,
            approved_for_decision=approved,
            bull_finding=bull_finding,
            bear_finding=bear_finding,
            validation_finding=validation_finding,
            bull_probability_pct=bull_prob_pct,
            bear_probability_pct=bear_prob_pct,
            unresolved_red_flags=unresolved_red_flags,
            escalation_reasons=escalation_reasons,
            summary=summary,
        )
