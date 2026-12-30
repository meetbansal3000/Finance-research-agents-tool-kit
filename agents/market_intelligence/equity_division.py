"""
agents/market_intelligence/equity_division.py - Division 2: Equity Research
(1 Lead + 3 Specialists) with strictly disjoint scopes and zero-fabrication guarantees.

Specialists:
  - FundamentalResearchAnalyst     -> owns `financial_statements_valuation`
  - FinancialForensicsAnalyst      -> owns `accounting_forensics_footnotes`
  - PreEarningsIntelligenceAnalyst -> owns `earnings_calendar_implied_move`
Lead:
  - EquityResearchLead             -> synthesizes `DivisionDossier` (division_id="equity_research")
"""

from __future__ import annotations

import datetime
import math
from typing import Any, Dict, List, Optional, Sequence

from agents.market_intelligence.schemas import (
    AGENT_REGISTRY,
    AgentSpec,
    DivisionDossier,
    FindingStatus,
    SignalDirection,
    SpecialistFinding,
    signal_to_score,
)
from agents.market_intelligence.sources import MarketIntelligenceSourceHub
from tools.ledger import ProvenanceLedger

_SPEC_MAP: Dict[str, AgentSpec] = {spec.agent_id: spec for spec in AGENT_REGISTRY}


def _clean_ticker(ticker: str) -> str:
    return str(ticker or "").strip().upper()


def _safe_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _dedupe(items: Sequence[str], limit: int = 20) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    for raw in items:
        s = str(raw or "").strip()
        if not s:
            continue
        key = s.lower()
        if key not in seen:
            seen.add(key)
            out.append(s)
            if len(out) >= limit:
                break
    return out


def _record_ledger(
    ledger: Optional[ProvenanceLedger],
    *,
    tool: str,
    inputs: Dict[str, Any],
    output: Any,
    source: str,
    ticker: str,
    source_tag: str,
    notes: str,
    payload: Optional[Any] = None,
    input_refs: Optional[List[str]] = None,
) -> Optional[str]:
    if ledger is None:
        return None
    try:
        return ledger.record(
            tool=tool,
            inputs=inputs,
            output=output,
            raw_value=output,
            source=source,
            ticker=ticker,
            source_tag=source_tag,
            notes=notes,
            payload=payload if payload is not None else output,
            input_refs=input_refs,
        )
    except Exception:
        return None


def _make_finding(
    agent_id: str,
    *,
    status: FindingStatus,
    signal: SignalDirection = "unknown",
    confidence: float = 0.0,
    period_end: Optional[str] = None,
    summary: str = "",
    metrics: Optional[Dict[str, Any]] = None,
    key_points: Optional[List[str]] = None,
    red_flags: Optional[List[str]] = None,
    sources: Optional[List[str]] = None,
    ledger_ids: Optional[List[str]] = None,
    warnings: Optional[List[str]] = None,
) -> SpecialistFinding:
    spec = _SPEC_MAP[agent_id]
    return SpecialistFinding(
        agent_id=spec.agent_id,
        agent_name=spec.name,
        division=spec.division,
        status=status,
        signal=signal,
        confidence=round(max(0.0, min(1.0, float(confidence))), 3),
        period_end=period_end,
        summary=summary,
        metrics=metrics or {},
        key_points=_dedupe(key_points or [], limit=12),
        red_flags=_dedupe(red_flags or [], limit=12),
        sources=_dedupe(sources or [], limit=12),
        ledger_ids=_dedupe([lid for lid in (ledger_ids or []) if lid], limit=20),
        reused_modules=list(spec.reused_modules),
        warnings=_dedupe(warnings or [], limit=12),
    )


def _parse_iso_datetime(raw: Any) -> Optional[datetime.datetime]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.lower() in ("nat", "none", "nan"):
        return None
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except ValueError:
        pass
    if len(s) >= 10:
        try:
            d = datetime.date.fromisoformat(s[:10])
            return datetime.datetime(d.year, d.month, d.day, tzinfo=datetime.timezone.utc)
        except ValueError:
            return None
    return None


def _estimate_annualized_hist_vol(bars: Any, window: int = 30) -> Optional[float]:
    if bars is None:
        return None
    try:
        if getattr(bars, "empty", True) or "Close" not in bars.columns:
            return None
        closes = bars["Close"].dropna()
        if len(closes) < 10:
            return None
        tail = closes.tail(window + 1)
        log_rets: List[float] = []
        vals = [float(v) for v in tail.tolist()]
        for i in range(1, len(vals)):
            if vals[i - 1] > 0 and vals[i] > 0:
                log_rets.append(math.log(vals[i] / vals[i - 1]))
        if len(log_rets) < 5:
            return None
        mean_r = sum(log_rets) / len(log_rets)
        var = sum((r - mean_r) ** 2 for r in log_rets) / (len(log_rets) - 1)
        ann_vol = math.sqrt(max(0.0, var) * 252.0)
        return round(ann_vol, 4) if ann_vol > 0 else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Specialist 1: Fundamental Research Analyst (owns `financial_statements_valuation`)
# ---------------------------------------------------------------------------
class FundamentalResearchAnalyst:
    """Evaluates valuation multiples, growth, margins, ROE, and debt/equity ONLY."""

    agent_id = "fundamental_research_analyst"

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger if ledger is not None else source_hub.ledger

    def analyze(
        self,
        ticker: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> SpecialistFinding:
        sym = _clean_ticker(ticker)
        ctx = context or {}
        warnings: List[str] = []
        sources: List[str] = []
        ledger_ids: List[str] = []
        key_points: List[str] = []
        red_flags: List[str] = []

        snap = self.source_hub.get_fundamental_snapshot(sym) or {}
        cik = self.source_hub.get_sec_cik(sym)
        filing_links = self.source_hub.get_sec_filing_links(sym)
        if filing_links:
            sources.extend(
                [
                    filing_links["companyfacts"],
                    filing_links["submissions"],
                    filing_links["edgar_browse_10k"],
                    filing_links["edgar_browse_10q"],
                ]
            )
        if snap.get("ledger_id"):
            ledger_ids.append(str(snap["ledger_id"]))

        for note in snap.get("data_quality_notes") or []:
            warnings.append(str(note))

        # Strictly financial-statement & valuation fields (NO price returns / 52w range)
        fwd_pe = _safe_float(snap.get("forward_pe"))
        trail_pe = _safe_float(snap.get("trailing_pe"))
        ev_ebitda = _safe_float(snap.get("ev_to_ebitda"))
        p_s = _safe_float(snap.get("price_to_sales"))
        mcap = _safe_float(snap.get("market_cap"))
        mcap_fmt = snap.get("market_cap_fmt")
        rev_growth = _safe_float(snap.get("yoy_revenue_growth_pct"))
        op_margin = _safe_float(snap.get("operating_margin_pct"))
        fcf_margin = _safe_float(snap.get("fcf_margin_pct"))
        roe = _safe_float(snap.get("roe_pct"))
        d_to_e = _safe_float(snap.get("debt_to_equity"))

        has_snap_metrics = any(
            x is not None for x in (fwd_pe, trail_pe, ev_ebitda, p_s, mcap, rev_growth, op_margin, fcf_margin, roe, d_to_e)
        )
        if has_snap_metrics:
            sources.append("data.quant_compute.compute_fundamental_snapshot")
        else:
            warnings.append(f"Fundamental snapshot unavailable for {sym} ({snap.get('reason') or 'missing'}).")

        sec_metrics: Dict[str, Any] = {}
        if not self.source_hub.offline and bool(ctx.get("run_sec_analyst")):
            try:
                from agents.analyst import AnalystAgent

                analyst = AnalystAgent(ledger=self.ledger)
                res = analyst.run_workflow(sym, enable_ai=False, enable_rag=False)
                raw_m = res.get("metrics") or {}
                if raw_m:
                    sec_metrics = {
                        "rev_growth_pct": _safe_float(raw_m.get("rev_growth_pct")),
                        "op_margin_pct": _safe_float(raw_m.get("op_margin_pct")),
                        "net_margin_pct": _safe_float(raw_m.get("net_margin_pct")),
                        "fcf_yield_pct": _safe_float(raw_m.get("fcf_yield_pct")),
                        "dcf_fair_value": _safe_float(raw_m.get("dcf_fair_value")),
                        "implied_growth_pct": _safe_float(raw_m.get("implied_growth_pct")),
                    }
                    sources.append("agents.analyst.AnalystAgent")
            except Exception as exc:
                warnings.append(f"Optional SEC AnalystAgent run failed ({str(exc)[:120]}).")

        if not has_snap_metrics and not sec_metrics:
            return _make_finding(
                self.agent_id,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"Financial statements and valuation multiples unavailable for {sym}.",
                metrics={"cik": cik},
                sources=sources,
                ledger_ids=ledger_ids,
                warnings=warnings,
            )

        # Deterministic quality & valuation scoring (purely fundamental, no forensics/returns)
        bull_pts = 0
        bear_pts = 0
        if rev_growth is not None:
            if rev_growth >= 12.0:
                bull_pts += 2
            elif rev_growth >= 4.0:
                bull_pts += 1
            elif rev_growth < 0.0:
                bear_pts += 2
                red_flags.append(f"Negative YoY revenue growth ({rev_growth:+.1f}%).")
        if op_margin is not None:
            if op_margin >= 20.0:
                bull_pts += 2
            elif op_margin >= 10.0:
                bull_pts += 1
            elif op_margin < 0.0:
                bear_pts += 2
                red_flags.append(f"Negative operating margin ({op_margin:.1f}%).")
        if fcf_margin is not None:
            if fcf_margin >= 15.0:
                bull_pts += 1
            elif fcf_margin < 0.0:
                bear_pts += 1
        if roe is not None:
            if roe >= 15.0:
                bull_pts += 1
            elif roe < 0.0:
                bear_pts += 1
        if fwd_pe is not None:
            if 0 < fwd_pe <= 22.0:
                bull_pts += 1
            elif fwd_pe >= 45.0:
                bear_pts += 1
                red_flags.append(f"Elevated forward P/E multiple ({fwd_pe:.1f}x).")
        if d_to_e is not None and d_to_e > 250.0:
            bear_pts += 1

        if bull_pts >= bear_pts + 2:
            signal: SignalDirection = "bullish"
        elif bear_pts >= bull_pts + 2:
            signal = "bearish"
        elif bear_pts > bull_pts:
            signal = "caution"
        else:
            signal = "neutral"

        populated = sum(
            1 for x in (fwd_pe, trail_pe, ev_ebitda, p_s, rev_growth, op_margin, fcf_margin, roe, d_to_e) if x is not None
        )
        status: FindingStatus = "ok" if populated >= 5 else "partial"
        confidence = min(0.92, 0.30 + 0.06 * populated + (0.08 if sec_metrics else 0.0))

        val_parts = []
        if fwd_pe is not None:
            val_parts.append(f"Fwd P/E {fwd_pe:.1f}x")
        if ev_ebitda is not None:
            val_parts.append(f"EV/EBITDA {ev_ebitda:.1f}x")
        if p_s is not None:
            val_parts.append(f"P/S {p_s:.1f}x")
        if val_parts:
            key_points.append(f"Valuation multiples: {', '.join(val_parts)}.")

        prof_parts = []
        if rev_growth is not None:
            prof_parts.append(f"YoY Rev {rev_growth:+.1f}%")
        if op_margin is not None:
            prof_parts.append(f"OpM {op_margin:.1f}%")
        if fcf_margin is not None:
            prof_parts.append(f"FCFM {fcf_margin:.1f}%")
        if roe is not None:
            prof_parts.append(f"ROE {roe:.1f}%")
        if prof_parts:
            key_points.append(f"Growth & profitability: {', '.join(prof_parts)}.")
        if d_to_e is not None:
            key_points.append(f"Debt/Equity ratio: {d_to_e:.1f}%.")
        if sec_metrics.get("dcf_fair_value") is not None:
            key_points.append(f"SEC Analyst DCF fair value: ${sec_metrics['dcf_fair_value']:.2f}.")

        metrics: Dict[str, Any] = {
            "cik": cik,
            "sector": snap.get("sector"),
            "industry": snap.get("industry"),
            "market_cap": mcap,
            "market_cap_fmt": mcap_fmt,
            "forward_pe": fwd_pe,
            "trailing_pe": trail_pe,
            "ev_to_ebitda": ev_ebitda,
            "price_to_sales": p_s,
            "yoy_revenue_growth_pct": rev_growth,
            "operating_margin_pct": op_margin,
            "fcf_margin_pct": fcf_margin,
            "roe_pct": roe,
            "debt_to_equity": d_to_e,
        }
        if sec_metrics:
            metrics["sec_analyst_metrics"] = sec_metrics

        l_id = _record_ledger(
            self.ledger,
            tool="market_intelligence.fundamental_research_analyst",
            inputs={"ticker": sym, "cik": cik},
            output={
                "forward_pe": fwd_pe,
                "ev_to_ebitda": ev_ebitda,
                "price_to_sales": p_s,
                "yoy_revenue_growth_pct": rev_growth,
                "operating_margin_pct": op_margin,
                "fcf_margin_pct": fcf_margin,
            },
            source="Fundamental Snapshot" + (" + SEC AnalystAgent" if sec_metrics else ""),
            ticker=sym,
            source_tag="SEC" if sec_metrics else "yfinance",
            notes=f"Fundamental valuation & profitability profile for {sym}",
            payload=metrics,
            input_refs=list(ledger_ids) or None,
        )
        if l_id:
            ledger_ids.append(l_id)

        summary = (
            f"{sym} fundamentals: "
            + (", ".join(val_parts[:3]) if val_parts else "multiples n/a")
            + (f" | {', '.join(prof_parts[:2])}" if prof_parts else "")
            + "."
        )
        return _make_finding(
            self.agent_id,
            status=status,
            signal=signal,
            confidence=confidence,
            summary=summary,
            metrics=metrics,
            key_points=key_points,
            red_flags=red_flags,
            sources=sources,
            ledger_ids=ledger_ids,
            warnings=warnings,
        )


# ---------------------------------------------------------------------------
# Specialist 2: Financial Forensics Analyst (owns `accounting_forensics_footnotes`)
# ---------------------------------------------------------------------------
class FinancialForensicsAnalyst:
    """Audits footnotes (customer concentration), cash-conversion gap, and leverage stress ONLY.
    Explicitly EXCLUDES valuation multiples and DCF.
    """

    agent_id = "financial_forensics_analyst"

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger if ledger is not None else source_hub.ledger

    def analyze(
        self,
        ticker: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> SpecialistFinding:
        sym = _clean_ticker(ticker)
        ctx = context or {}
        warnings: List[str] = []
        sources: List[str] = []
        ledger_ids: List[str] = []
        key_points: List[str] = []
        red_flags: List[str] = []

        cik = self.source_hub.get_sec_cik(sym)
        filing_links = self.source_hub.get_sec_filing_links(sym)
        if filing_links:
            sources.extend(
                [
                    filing_links["submissions"],
                    filing_links["edgar_browse_10k"],
                    filing_links["edgar_browse_10q"],
                    filing_links["companyfacts"],
                ]
            )
        snap = self.source_hub.get_fundamental_snapshot(sym) or {}
        if snap.get("ledger_id"):
            ledger_ids.append(str(snap["ledger_id"]))

        # Strictly forensic / accounting-quality fields (NO valuation multiples/DCF)
        op_margin = _safe_float(snap.get("operating_margin_pct"))
        fcf_margin = _safe_float(snap.get("fcf_margin_pct"))
        d_to_e = _safe_float(snap.get("debt_to_equity"))
        roe = _safe_float(snap.get("roe_pct"))

        has_quant_forensics = any(x is not None for x in (op_margin, fcf_margin, d_to_e))
        if has_quant_forensics:
            sources.append("data.quant_compute.compute_fundamental_snapshot")

        cash_conv_gap: Optional[float] = None
        if op_margin is not None and fcf_margin is not None:
            cash_conv_gap = round(op_margin - fcf_margin, 2)
            key_points.append(
                f"Cash-conversion check: OpM {op_margin:.1f}% vs. FCFM {fcf_margin:.1f}% (gap {cash_conv_gap:+.1f} pp)."
            )
            if fcf_margin < 0.0 and op_margin > 5.0:
                red_flags.append(
                    f"Severe cash-conversion divergence: positive operating margin ({op_margin:.1f}%) "
                    f"with negative FCF margin ({fcf_margin:.1f}%)."
                )
            elif cash_conv_gap > 15.0:
                red_flags.append(
                    f"Wide accrual/cash gap: operating margin exceeds FCF margin by {cash_conv_gap:.1f} pp."
                )

        if d_to_e is not None:
            if d_to_e > 200.0:
                red_flags.append(f"High leverage stress: Debt/Equity at {d_to_e:.1f}%.")
            elif d_to_e > 120.0:
                key_points.append(f"Moderate balance-sheet leverage: Debt/Equity at {d_to_e:.1f}%.")
            else:
                key_points.append(f"Conservative leverage: Debt/Equity at {d_to_e:.1f}%.")

        leverage_inflated_roe = False
        if roe is not None and d_to_e is not None and roe > 80.0 and d_to_e > 150.0:
            leverage_inflated_roe = True
            red_flags.append(
                f"Potential leverage-inflated ROE ({roe:.1f}% paired with Debt/Equity {d_to_e:.1f}%)."
            )

        # Optional SEC footnote extraction via NoteExtractorAgent
        note_status = "UNAVAILABLE"
        max_cust_pct: Optional[float] = None
        has_conc_gt_10: Optional[bool] = None
        customers: List[Any] = []
        quoted_snippet = ""
        disclosure_type: Optional[str] = None

        if self.source_hub.offline:
            warnings.append("Offline mode enabled; SEC footnote extraction via NoteExtractorAgent skipped.")
        elif not cik:
            warnings.append(f"No SEC CIK resolved for {sym}; 10-K footnote extraction skipped.")
        else:
            try:
                from agents.note_extractor import NoteExtractorAgent

                extractor = NoteExtractorAgent(ledger=self.ledger)
                nres = extractor.extract_notes_disclosure(
                    ticker=sym,
                    cik=cik,
                    accn=ctx.get("accn"),
                )
                note_status = str(nres.get("status") or "UNAVAILABLE")
                max_cust_pct = _safe_float(nres.get("max_customer_concentration_pct"))
                has_conc_gt_10 = nres.get("has_concentration_above_10")
                customers = list(nres.get("customers") or [])
                quoted_snippet = str(nres.get("quoted_snippet") or "")
                disclosure_type = nres.get("disclosure_type")
                if nres.get("ledger_id"):
                    ledger_ids.append(str(nres["ledger_id"]))
                if note_status == "SUCCESS":
                    sources.append("agents.note_extractor.NoteExtractorAgent")
                    if has_conc_gt_10:
                        red_flags.append(
                            f"Customer concentration risk (>10%): max single customer {max_cust_pct:.1f}% of revenue."
                        )
                    elif disclosure_type == "DIVERSIFIED_BELOW_10_PERCENT":
                        key_points.append("SEC 10-K footnotes confirm diversified customer base (<10% threshold).")
                else:
                    warnings.append(f"SEC footnote extraction returned status '{note_status}' for {sym}.")
            except Exception as exc:
                warnings.append(f"NoteExtractorAgent failed for {sym} ({str(exc)[:120]}).")

        footnote_ok = note_status == "SUCCESS"
        if not has_quant_forensics and not footnote_ok:
            return _make_finding(
                self.agent_id,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"Accounting forensics and SEC footnotes unavailable for {sym}.",
                metrics={
                    "cik": cik,
                    "note_status": note_status,
                    "cash_conversion_gap_pp": None,
                    "max_customer_concentration_pct": None,
                },
                sources=sources,
                ledger_ids=ledger_ids,
                warnings=warnings,
            )

        if len(red_flags) >= 2:
            signal: SignalDirection = "bearish"
        elif len(red_flags) == 1:
            signal = "caution"
        else:
            signal = "bullish"

        status: FindingStatus = "ok" if (has_quant_forensics and footnote_ok) else "partial"
        confidence = 0.85 if status == "ok" else (0.55 if has_quant_forensics else 0.50)

        metrics: Dict[str, Any] = {
            "cik": cik,
            "note_status": note_status,
            "disclosure_type": disclosure_type,
            "max_customer_concentration_pct": max_cust_pct,
            "has_concentration_above_10": has_conc_gt_10,
            "customers": customers[:10],
            "quoted_snippet": quoted_snippet[:400],
            "cash_conversion_gap_pp": cash_conv_gap,
            "operating_margin_pct": op_margin,
            "fcf_margin_pct": fcf_margin,
            "debt_to_equity": d_to_e,
            "leverage_inflated_roe_flag": leverage_inflated_roe,
            "red_flag_count": len(red_flags),
        }

        l_id = _record_ledger(
            self.ledger,
            tool="market_intelligence.financial_forensics_analyst",
            inputs={"ticker": sym, "cik": cik},
            output={
                "note_status": note_status,
                "cash_conversion_gap_pp": cash_conv_gap,
                "max_customer_concentration_pct": max_cust_pct,
                "debt_to_equity": d_to_e,
                "red_flag_count": len(red_flags),
            },
            source="NoteExtractorAgent + Accounting Quality Checks",
            ticker=sym,
            source_tag="SEC_AUDITED_NOTE" if footnote_ok else "yfinance",
            notes=f"Forensic accounting & footnote check for {sym} ({len(red_flags)} flag(s)).",
            payload=metrics,
            input_refs=list(ledger_ids) or None,
        )
        if l_id:
            ledger_ids.append(l_id)

        summary = (
            f"Forensic quality check for {sym}: {len(red_flags)} red flag(s)"
            + (f", cash gap {cash_conv_gap:+.1f} pp" if cash_conv_gap is not None else "")
            + (f", footnotes={note_status}." if cik else ", footnotes=no_cik.")
        )
        return _make_finding(
            self.agent_id,
            status=status,
            signal=signal,
            confidence=confidence,
            summary=summary,
            metrics=metrics,
            key_points=key_points,
            red_flags=red_flags,
            sources=sources,
            ledger_ids=ledger_ids,
            warnings=warnings,
        )


# ---------------------------------------------------------------------------
# Specialist 3: Pre-Earnings Intelligence Analyst (owns `earnings_calendar_implied_move`)
# ---------------------------------------------------------------------------
class PreEarningsIntelligenceAnalyst:
    """Tracks earnings calendar, EPS surprise history, and ATM straddle implied move ONLY.
    Reads STRICTLY the `earnings_dates` slice of `get_ownership_and_short_data`.
    """

    agent_id = "pre_earnings_intelligence_analyst"

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger if ledger is not None else source_hub.ledger

    @staticmethod
    def _parse_earnings_dates(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        now = datetime.datetime.now(datetime.timezone.utc)
        upcoming: List[datetime.datetime] = []
        reported: List[Dict[str, Any]] = []

        for row in records:
            if not isinstance(row, dict):
                continue
            raw_dt = row.get("Earnings Date") or row.get("earnings_date") or row.get("index") or row.get("Date")
            dt = _parse_iso_datetime(raw_dt)
            eps_est = _safe_float(row.get("EPS Estimate") if "EPS Estimate" in row else row.get("eps_estimate"))
            eps_rep = _safe_float(row.get("Reported EPS") if "Reported EPS" in row else row.get("reported_eps"))
            surp = _safe_float(
                row.get("Surprise(%)")
                if "Surprise(%)" in row
                else (row.get("Surprise (%)") if "Surprise (%)" in row else row.get("surprise_pct"))
            )
            if dt is not None and dt >= now and eps_rep is None:
                upcoming.append(dt)
            elif eps_rep is not None or surp is not None:
                reported.append(
                    {
                        "date": dt.isoformat()[:10] if dt else None,
                        "dt": dt,
                        "eps_estimate": eps_est,
                        "reported_eps": eps_rep,
                        "surprise_pct": surp,
                    }
                )

        upcoming.sort()
        reported.sort(
            key=lambda x: x["dt"] or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc),
            reverse=True,
        )

        next_dt = upcoming[0] if upcoming else None
        days_to_next = max(0, (next_dt - now).days) if next_dt else None

        beats = 0
        misses = 0
        in_line = 0
        surprises: List[float] = []
        beat_streak = 0
        streak_open = True
        for item in reported:
            s_val = item["surprise_pct"]
            if s_val is None and item["reported_eps"] is not None and item["eps_estimate"] is not None:
                est = item["eps_estimate"]
                diff = item["reported_eps"] - est
                s_val = (diff / abs(est)) * 100.0 if abs(est) > 0 else (1.0 if diff > 0 else (-1.0 if diff < 0 else 0.0))
            if s_val is not None:
                surprises.append(s_val)
                if s_val > 0.01:
                    beats += 1
                    if streak_open:
                        beat_streak += 1
                elif s_val < -0.01:
                    misses += 1
                    streak_open = False
                else:
                    in_line += 1
                    streak_open = False

        avg_surp = round(sum(surprises) / len(surprises), 2) if surprises else None
        last_surp = round(surprises[0], 2) if surprises else None
        total_prints = beats + misses + in_line
        beat_rate_pct = round((beats / total_prints) * 100.0, 2) if total_prints > 0 else None

        return {
            "next_earnings_date": next_dt.isoformat()[:10] if next_dt else None,
            "days_to_earnings": days_to_next,
            "historical_prints_count": total_prints,
            "beat_count": beats,
            "miss_count": misses,
            "in_line_count": in_line,
            "beat_rate_pct": beat_rate_pct,
            "beat_streak": beat_streak,
            "avg_eps_surprise_pct": avg_surp,
            "last_surprise_pct": last_surp,
        }

    def analyze(
        self,
        ticker: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> SpecialistFinding:
        sym = _clean_ticker(ticker)
        ctx = context or {}
        warnings: List[str] = []
        sources: List[str] = []
        ledger_ids: List[str] = []
        key_points: List[str] = []
        red_flags: List[str] = []

        # STRICT scope: read ONLY the `earnings_dates` slice
        ownership_payload = self.source_hub.get_ownership_and_short_data(sym) or {}
        earnings_rows = ownership_payload.get("earnings_dates") or []
        parsed = self._parse_earnings_dates(earnings_rows)
        has_calendar = bool(parsed["next_earnings_date"] or parsed["historical_prints_count"] > 0)
        if has_calendar:
            sources.append(str(ownership_payload.get("source") or "yfinance") + ":earnings_dates")
        else:
            warnings.append(f"Earnings calendar/surprise history unavailable for {sym}.")

        # Spot price and volatility for Black-Scholes ATM straddle implied move
        quote = self.source_hub.get_quote(sym) or {}
        spot_price = _safe_float(quote.get("price"))
        if spot_price is None:
            snap = self.source_hub.get_fundamental_snapshot(sym) or {}
            spot_price = _safe_float(snap.get("current_price"))

        vol_source = "context_iv"
        vol = _safe_float(ctx.get("implied_volatility"))
        if vol is None:
            ohlcv = self.source_hub.get_ohlcv_history(sym, period="3mo", interval="1d") or {}
            vol = _estimate_annualized_hist_vol(ohlcv.get("bars"), window=30)
            vol_source = "historical_vol_proxy" if vol is not None else "unavailable"
            if vol is not None:
                warnings.append(
                    "Live options IV not supplied; ATM straddle implied move uses 30d annualized historical volatility proxy."
                )

        dte_days = parsed["days_to_earnings"]
        if dte_days is None or dte_days <= 0:
            dte_days_eff = int(ctx.get("fallback_dte_days") or 30)
        else:
            dte_days_eff = dte_days
        t_years = max(1.0 / 365.0, float(dte_days_eff) / 365.0)
        r_free = float(_safe_float(ctx.get("risk_free_rate")) or 0.045)
        div_y = float(_safe_float(ctx.get("dividend_yield")) or 0.0)

        straddle_metrics: Dict[str, Any] = {
            "atm_straddle_price": None,
            "implied_move_pct": None,
            "vol_input": vol,
            "vol_source": vol_source,
            "dte_used_days": dte_days_eff,
        }
        has_straddle = False
        if spot_price is not None and spot_price > 0 and vol is not None and vol > 0:
            try:
                from agents.options_greek_agent import OptionsGreekStrategist

                strategist = OptionsGreekStrategist(ledger=self.ledger)
                call_res = strategist.analyze_contract(
                    underlying_ticker=sym,
                    spot_price=spot_price,
                    strike_price=spot_price,
                    time_to_expiry_years=t_years,
                    volatility=vol,
                    risk_free_rate=r_free,
                    dividend_yield=div_y,
                    option_type="call",
                )
                put_res = strategist.analyze_contract(
                    underlying_ticker=sym,
                    spot_price=spot_price,
                    strike_price=spot_price,
                    time_to_expiry_years=t_years,
                    volatility=vol,
                    risk_free_rate=r_free,
                    dividend_yield=div_y,
                    option_type="put",
                )
                c_g = call_res["greeks"]
                p_g = put_res["greeks"]
                straddle_px = round(float(c_g["price"]) + float(p_g["price"]), 2)
                imp_move_pct = round((straddle_px / spot_price) * 100.0, 2)
                straddle_metrics.update(
                    {
                        "spot_price": round(spot_price, 4),
                        "atm_straddle_price": straddle_px,
                        "implied_move_pct": imp_move_pct,
                        "straddle_gamma": round(float(c_g["gamma"]) + float(p_g["gamma"]), 6),
                        "straddle_vega_point": round(float(c_g["vega"]) + float(p_g["vega"]), 4)
                        if "vega" in c_g
                        else None,
                        "straddle_theta_daily": round(float(c_g["theta_daily"]) + float(p_g["theta_daily"]), 4)
                        if "theta_daily" in c_g
                        else None,
                    }
                )
                for lid in (call_res.get("provenance_ledger_id"), put_res.get("provenance_ledger_id")):
                    if lid:
                        ledger_ids.append(str(lid))
                sources.append("agents.options_greek_agent.OptionsGreekStrategist")
                has_straddle = True
            except Exception as exc:
                warnings.append(f"OptionsGreekStrategist straddle pricing failed ({str(exc)[:120]}).")

        if not has_calendar and not has_straddle:
            return _make_finding(
                self.agent_id,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"Pre-earnings calendar and implied move unavailable for {sym}.",
                metrics={**parsed, **straddle_metrics},
                sources=sources,
                ledger_ids=ledger_ids,
                warnings=warnings,
            )

        if parsed["next_earnings_date"]:
            key_points.append(
                f"Next earnings date: {parsed['next_earnings_date']} ({parsed['days_to_earnings']}d away)."
            )
        if parsed["historical_prints_count"] > 0:
            key_points.append(
                f"EPS surprise track record: {parsed['beat_count']}B/{parsed['miss_count']}M/"
                f"{parsed['in_line_count']}IL (streak {parsed['beat_streak']}, avg {parsed['avg_eps_surprise_pct']}%)."
            )
        if has_straddle:
            label = "implied move" if vol_source == "context_iv" else "vol-proxy expected move"
            key_points.append(
                f"ATM straddle {label}: ±{straddle_metrics['implied_move_pct']:.2f}% "
                f"(${straddle_metrics['atm_straddle_price']:.2f} over {dte_days_eff}d, σ={vol*100:.1f}%)."
            )

        beat_rate = parsed["beat_rate_pct"]
        imp_mv = _safe_float(straddle_metrics.get("implied_move_pct"))
        imminent = parsed["days_to_earnings"] is not None and parsed["days_to_earnings"] <= 7
        if imminent and imp_mv is not None and imp_mv >= 8.0:
            red_flags.append(
                f"Binary earnings event risk: print in {parsed['days_to_earnings']}d with ±{imp_mv:.1f}% expected move."
            )

        if imminent:
            signal: SignalDirection = "caution"
        elif beat_rate is not None and beat_rate >= 75.0 and parsed["beat_streak"] >= 2:
            signal = "bullish"
        elif beat_rate is not None and (beat_rate <= 25.0 or parsed["miss_count"] >= 3):
            signal = "bearish"
        else:
            signal = "neutral"

        status: FindingStatus = "ok" if (has_calendar and has_straddle and vol_source == "context_iv") else "partial"
        confidence = 0.85 if status == "ok" else (0.60 if (has_calendar and has_straddle) else 0.45)

        metrics = {**parsed, **straddle_metrics}
        l_id = _record_ledger(
            self.ledger,
            tool="market_intelligence.pre_earnings_intelligence_analyst",
            inputs={"ticker": sym, "vol_source": vol_source, "dte_days": dte_days_eff},
            output={
                "next_earnings_date": parsed["next_earnings_date"],
                "beat_rate_pct": beat_rate,
                "beat_streak": parsed["beat_streak"],
                "implied_move_pct": imp_mv,
            },
            source="Earnings Calendar + OptionsGreekStrategist",
            ticker=sym,
            source_tag="yfinance",
            notes=f"Pre-earnings setup for {sym}",
            payload=metrics,
            input_refs=list(ledger_ids) or None,
        )
        if l_id:
            ledger_ids.append(l_id)

        summary = (
            f"Pre-earnings ({sym}): "
            + (f"next={parsed['next_earnings_date']}" if parsed["next_earnings_date"] else "date=n/a")
            + (f", beat rate={beat_rate:.0f}%" if beat_rate is not None else "")
            + (f", straddle ±{imp_mv:.2f}%." if imp_mv is not None else ".")
        )
        return _make_finding(
            self.agent_id,
            status=status,
            signal=signal,
            confidence=confidence,
            summary=summary,
            metrics=metrics,
            key_points=key_points,
            red_flags=red_flags,
            sources=sources,
            ledger_ids=ledger_ids,
            warnings=warnings,
        )


# ---------------------------------------------------------------------------
# Division 2 Lead: Equity Research Lead
# ---------------------------------------------------------------------------
class EquityResearchLead:
    """Synthesizes fundamental valuation, forensic accounting, and pre-earnings setup."""

    agent_id = "equity_research_lead"
    division_id = "equity_research"

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger if ledger is not None else source_hub.ledger
        self.specialists = [
            FundamentalResearchAnalyst(source_hub=source_hub, ledger=self.ledger),
            FinancialForensicsAnalyst(source_hub=source_hub, ledger=self.ledger),
            PreEarningsIntelligenceAnalyst(source_hub=source_hub, ledger=self.ledger),
        ]

    def run(
        self,
        ticker: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> DivisionDossier:
        sym = _clean_ticker(ticker)
        spec = _SPEC_MAP[self.agent_id]
        findings: List[SpecialistFinding] = [
            specialist.analyze(sym, context=context) for specialist in self.specialists
        ]

        weights = {
            "fundamental_research_analyst": 0.50,
            "financial_forensics_analyst": 0.30,
            "pre_earnings_intelligence_analyst": 0.20,
        }

        weighted_sum = 0.0
        weight_total = 0.0
        conf_values: List[float] = []
        for f in findings:
            if f.status == "data_unavailable":
                continue
            conf_values.append(f.confidence)
            w = weights.get(f.agent_id, 0.0)
            if w > 0:
                weighted_sum += signal_to_score(f.signal, f.confidence) * w
                weight_total += w

        available_count = sum(1 for f in findings if f.status != "data_unavailable")
        if available_count == 0:
            div_status: FindingStatus = "data_unavailable"
            div_score = 50.0
            div_signal: SignalDirection = "unknown"
            div_conf = 0.0
        else:
            div_status = "ok" if all(f.status == "ok" for f in findings) else "partial"
            div_score = round(weighted_sum / weight_total, 2) if weight_total > 0 else 50.0
            if div_score >= 60.0:
                div_signal = "bullish"
            elif div_score <= 40.0:
                div_signal = "bearish"
            elif any(f.agent_id == "financial_forensics_analyst" and f.signal in ("caution", "bearish") for f in findings):
                div_signal = "caution"
            else:
                div_signal = "neutral"
            div_conf = round(sum(conf_values) / len(conf_values), 3) if conf_values else 0.0

        key_points = _dedupe([kp for f in findings for kp in f.key_points], limit=16)
        red_flags = _dedupe([rf for f in findings for rf in f.red_flags], limit=16)
        warnings = _dedupe([w for f in findings for w in f.warnings], limit=16)
        ledger_ids = _dedupe([lid for f in findings for lid in f.ledger_ids], limit=30)

        synth_id = _record_ledger(
            self.ledger,
            tool="market_intelligence.equity_research_lead",
            inputs={"ticker": sym},
            output={
                "status": div_status,
                "signal": div_signal,
                "score": div_score,
                "confidence": div_conf,
                "available_specialists": available_count,
            },
            source="Division 2 Equity Research Synthesis",
            ticker=sym,
            source_tag="SEC",
            notes=f"Equity Research division synthesis for {sym}",
            payload={
                "division_id": self.division_id,
                "ticker": sym,
                "status": div_status,
                "signal": div_signal,
                "score": div_score,
                "confidence": div_conf,
                "specialists": {
                    f.agent_id: {"status": f.status, "signal": f.signal, "metrics": f.metrics}
                    for f in findings
                },
            },
            input_refs=list(ledger_ids) or None,
        )
        if synth_id:
            ledger_ids.append(synth_id)

        summary = (
            f"Equity Research Division ({sym}): status={div_status}, signal={div_signal}, "
            f"score={div_score:.1f}/100 ({available_count}/{len(findings)} specialists reporting)."
        )
        return DivisionDossier(
            division_id=self.division_id,
            lead_id=spec.agent_id,
            lead_name=spec.name,
            ticker=sym,
            status=div_status,
            signal=div_signal,
            score=div_score,
            confidence=div_conf,
            summary=summary,
            specialist_findings=findings,
            key_points=key_points,
            red_flags=red_flags,
            ledger_ids=ledger_ids,
            warnings=warnings,
        )
