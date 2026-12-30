"""
agents/market_intelligence/news_division.py - Division 1: Market News Research
(1 Lead + 5 Specialists) with strictly disjoint scopes and zero-fabrication guarantees.

Specialists:
  - NewsResearchAnalyst      -> owns `news_event_timeline`
  - SentimentAnalyst         -> owns `dual_lens_sentiment`
  - StockMovementAnalyst     -> owns `price_return_benchmark` (NO volume/RVOL/liquidity)
  - NewsCredibilityAnalyst   -> owns `news_source_credibility`
  - MarketImpactAnalyst      -> owns `catalyst_materiality`
Lead:
  - MarketNewsResearchLead   -> synthesizes `DivisionDossier` (division_id="market_news")
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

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

# Tiered source credibility registry (lowercase substring / domain token matching)
_TIER_1_OUTLETS: Tuple[str, ...] = (
    "reuters",
    "bloomberg",
    "wsj",
    "wall street journal",
    "financial times",
    "ft.com",
    "sec.gov",
    "sec ",
    "edgar",
    "cnbc",
    "associated press",
    "ap news",
    "apnews",
    "barron",
    "marketwatch",
)

_TIER_2_OUTLETS: Tuple[str, ...] = (
    "yahoo finance",
    "finance.yahoo",
    "seeking alpha",
    "seekingalpha",
    "morningstar",
    "forbes",
    "business insider",
    "investopedia",
    "benzinga",
    "nasdaq",
    "dow jones",
    "motley fool",
    "zacks",
    "investor's business daily",
    "investors.com",
    "finnhub",
    "marketaux",
    "the economist",
    "economist.com",
    "nikkei",
    "new york times",
    "nytimes",
    "washington post",
    "the guardian",
    "techcrunch",
    "the information",
    "axios",
)

_RUMOR_REGEX = re.compile(
    r"\b(unverified\s+rumor|anonymous\s+tip|rumor\s+has\s+it|allegedly\s+leaked|"
    r"to\s+the\s+moon|easy\s+money|can'?t\s+go\s+tits\s+up|10x\s+soon|buy\s+now\s+before)\b",
    re.IGNORECASE,
)

_FALLBACK_SPAM_REGEX = re.compile(
    r"(free\s+airdrop|guaranteed\s+returns?|dm\s+me\s+for|whatsapp\s+signal|"
    r"join\s+my\s+discord|100x\s+gem|pump\s+alert|crypto\s+giveaway|signal\s+group)",
    re.IGNORECASE,
)

_CATALYST_WEIGHTS: Dict[str, float] = {
    "M&A": 28.0,
    "GUIDANCE": 25.0,
    "EARNINGS": 22.0,
    "LITIGATION_RISK": 22.0,
    "REGULATORY": 20.0,
    "AI_PRODUCT": 16.0,
    "ANALYST_RATING": 12.0,
    "MACRO": 10.0,
}

_NEGATIVE_CATALYSTS = {"LITIGATION_RISK", "REGULATORY"}
_POSITIVE_BIAS_CATALYSTS = {"AI_PRODUCT"}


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


def _extract_headline_texts(news_payload: Dict[str, Any]) -> List[str]:
    """Normalize headline strings from `get_news_articles` payload."""
    out: List[str] = []
    for item in news_payload.get("headlines") or []:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, dict):
            title = str(item.get("title") or item.get("headline") or "").strip()
            if title:
                out.append(title)
    for item in news_payload.get("articles") or []:
        if isinstance(item, dict):
            title = str(item.get("title") or "").strip()
            if title:
                out.append(title)
    return _dedupe(out, limit=25)


def _extract_outlet_names(news_payload: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Return `(outlet_or_domain, sample_text)` pairs from news payload."""
    pairs: List[Tuple[str, str]] = []
    for src in news_payload.get("sources") or []:
        if isinstance(src, str) and src.strip():
            pairs.append((src.strip(), ""))
        elif isinstance(src, dict):
            name = str(src.get("name") or src.get("source") or src.get("url") or "").strip()
            if name:
                pairs.append((name, str(src.get("title") or "")))
    for art in news_payload.get("articles") or []:
        if isinstance(art, dict):
            name = str(art.get("source") or "").strip()
            if not name and art.get("url"):
                try:
                    name = urlparse(str(art["url"])).netloc
                except Exception:
                    name = ""
            if name:
                pairs.append((name, str(art.get("title") or "")))
    return pairs


def _compute_trailing_return_from_bars(bars: Any, trading_days: int) -> Optional[float]:
    if bars is None:
        return None
    try:
        if getattr(bars, "empty", True) or "Close" not in bars.columns:
            return None
        closes = bars["Close"].dropna()
        if len(closes) < 2:
            return None
        end_px = _safe_float(closes.iloc[-1])
        if end_px is None or end_px <= 0:
            return None
        if len(closes) <= trading_days:
            start_px = _safe_float(closes.iloc[0])
        else:
            start_px = _safe_float(closes.iloc[-1 - trading_days])
        if start_px is None or start_px <= 0:
            return None
        return round(((end_px / start_px) - 1.0) * 100.0, 2)
    except Exception:
        return None


def _compute_52w_range_from_bars(bars: Any) -> Dict[str, Optional[float]]:
    out: Dict[str, Optional[float]] = {
        "high_52w": None,
        "low_52w": None,
        "pct_from_52w_high": None,
        "pct_from_52w_low": None,
        "range_52w_position_pct": None,
    }
    if bars is None:
        return out
    try:
        if getattr(bars, "empty", True) or "Close" not in bars.columns:
            return out
        tail = bars.tail(252)
        closes = tail["Close"].dropna()
        if closes.empty:
            return out
        cur = _safe_float(closes.iloc[-1])
        hi_col = tail["High"].dropna() if "High" in tail.columns else closes
        lo_col = tail["Low"].dropna() if "Low" in tail.columns else closes
        hi = _safe_float(hi_col.max())
        lo = _safe_float(lo_col.min())
        if cur is None or hi is None or lo is None or cur <= 0 or hi <= 0 or lo <= 0:
            return out
        out["high_52w"] = round(hi, 2)
        out["low_52w"] = round(lo, 2)
        out["pct_from_52w_high"] = round(((cur / hi) - 1.0) * 100.0, 2)
        out["pct_from_52w_low"] = round(((cur / lo) - 1.0) * 100.0, 2)
        if hi > lo:
            out["range_52w_position_pct"] = round(max(0.0, min(100.0, ((cur - lo) / (hi - lo)) * 100.0)), 2)
    except Exception:
        pass
    return out


# ---------------------------------------------------------------------------
# Specialist 1: Research Analyst (owns `news_event_timeline`)
# ---------------------------------------------------------------------------
class NewsResearchAnalyst:
    """Compiles factual event timeline & headlines ONLY (no sentiment math, returns, or tiering)."""

    agent_id = "news_research_analyst"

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

        news_payload = self.source_hub.get_news_articles(sym) or {}
        query = str(
            ctx.get("research_query")
            or f"Recent factual corporate news events and timeline for {sym}"
        ).strip()
        research_payload = self.source_hub.get_deep_research(query, sym) or {}

        headlines = _extract_headline_texts(news_payload)
        outlet_names = _dedupe([name for name, _ in _extract_outlet_names(news_payload)], limit=10)
        news_count = int(news_payload.get("news_count") or len(headlines) or 0)
        news_available = bool(news_payload.get("available")) or news_count > 0 or bool(headlines)

        if news_payload.get("ledger_id"):
            ledger_ids.append(str(news_payload["ledger_id"]))
        if news_available:
            sources.append(str(news_payload.get("source") or "tools.google_news_scraper"))
        else:
            reason = str(news_payload.get("reason") or "no_articles_returned")
            warnings.append(f"News headlines unavailable for {sym} ({reason}).")

        research_text = str(research_payload.get("content") or "").strip()
        research_available = bool(research_payload.get("available")) and bool(research_text)
        if research_payload.get("ledger_id"):
            ledger_ids.append(str(research_payload["ledger_id"]))
        if research_available:
            sources.append(str(research_payload.get("source") or "tools.deep_researcher_client"))
        else:
            reason = str(research_payload.get("reason") or "unreachable")
            warnings.append(f"Deep research briefing unavailable for {sym} ({reason}).")

        # Extract timeline events factually (no polarity/sentiment/returns/tiering)
        timeline_events: List[Dict[str, Optional[str]]] = []
        for art in (news_payload.get("articles") or [])[:12]:
            if isinstance(art, dict) and art.get("title"):
                timeline_events.append(
                    {
                        "title": str(art["title"]).strip(),
                        "published_at": str(art.get("published_at") or "").strip() or None,
                        "outlet": str(art.get("source") or "").strip() or None,
                        "url": str(art.get("url") or "").strip() or None,
                    }
                )
        if not timeline_events and headlines:
            for h in headlines[:12]:
                timeline_events.append({"title": h, "published_at": None, "outlet": None, "url": None})

        if not news_available and not research_available:
            return _make_finding(
                self.agent_id,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"No factual news timeline or deep research briefing available for {sym}.",
                metrics={
                    "headline_count": 0,
                    "outlets_observed": [],
                    "deep_research_available": False,
                    "timeline_events": [],
                },
                sources=sources,
                ledger_ids=ledger_ids,
                warnings=warnings,
            )

        status: FindingStatus = "ok" if (news_available and research_available) else "partial"
        confidence = 0.8 if status == "ok" else (0.55 if len(headlines) >= 3 else 0.4)

        key_points: List[str] = []
        for h in headlines[:5]:
            key_points.append(f"Headline: {h}")
        if research_available:
            excerpt = research_text.replace("\n", " ").strip()[:240]
            key_points.append(f"Research briefing excerpt: {excerpt}")

        metrics: Dict[str, Any] = {
            "headline_count": len(headlines),
            "news_count_reported": news_count,
            "outlets_observed": outlet_names,
            "deep_research_available": research_available,
            "deep_research_chars": len(research_text),
            "timeline_events": timeline_events[:10],
        }
        if research_available:
            metrics["research_excerpt"] = research_text[:500]

        l_id = _record_ledger(
            self.ledger,
            tool="market_intelligence.news_research_analyst",
            inputs={"ticker": sym, "query": query},
            output={
                "headline_count": len(headlines),
                "deep_research_available": research_available,
                "outlets_count": len(outlet_names),
            },
            source="News Timeline + Deep Researcher",
            ticker=sym,
            source_tag="GOOGLE_NEWS",
            notes=f"Factual event timeline compiled for {sym} ({len(headlines)} headlines).",
            payload=metrics,
            input_refs=list(ledger_ids) or None,
        )
        if l_id:
            ledger_ids.append(l_id)

        summary = (
            f"Compiled {len(headlines)} factual headline(s) for {sym}"
            + (f" across {len(outlet_names)} outlet(s)" if outlet_names else "")
            + (" plus deep research briefing." if research_available else " (deep research unavailable).")
        )
        return _make_finding(
            self.agent_id,
            status=status,
            signal="neutral",  # Strictly factual timeline: no directional polarity math
            confidence=confidence,
            summary=summary,
            metrics=metrics,
            key_points=key_points,
            sources=sources,
            ledger_ids=ledger_ids,
            warnings=warnings,
        )


# ---------------------------------------------------------------------------
# Specialist 2: Sentiment Analyst (owns `dual_lens_sentiment`)
# ---------------------------------------------------------------------------
class SentimentAnalyst:
    """Computes retail vs. specialist sentiment, 7d velocity, and divergence flag ONLY."""

    agent_id = "sentiment_analyst"

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger if ledger is not None else source_hub.ledger

    def _score_bundle(
        self,
        sym: str,
        bundle_payload: Dict[str, Any],
        context: Dict[str, Any],
        warnings: List[str],
    ) -> Optional[Dict[str, Any]]:
        posts = bundle_payload.get("posts") or []
        if not posts:
            return None
        try:
            from agents.conviction_pipeline import score_dual_lens_sentiment
            from data.sentiment_ingest import DEFAULT_DB_PATH, IngestionBundle

            normalized = {
                "ticker": bundle_payload.get("ticker") or sym,
                "company_name": bundle_payload.get("company_name") or sym,
                "fetched_at": bundle_payload.get("fetched_at") or "",
                "cache_hit": bool(bundle_payload.get("cache_hit", False)),
                "current_price": _safe_float(bundle_payload.get("current_price")),
                "posts": posts,
                "source_statuses": bundle_payload.get("source_statuses") or [],
                "warnings": bundle_payload.get("warnings") or [],
            }
            bundle_obj = IngestionBundle.model_validate(normalized)
            db_path = context.get("sentiment_db_path", DEFAULT_DB_PATH)
            tel = score_dual_lens_sentiment(bundle_obj, db_path=db_path)
            return tel.model_dump()
        except Exception as exc:
            warnings.append(f"Dual-lens scorer fallback used ({str(exc)[:120]}).")

        # Graceful deterministic fallback using financial VADER when available
        try:
            from agents.conviction_pipeline import score_financial_text
        except Exception:
            warnings.append("Sentiment text scorer unavailable; cannot score posts.")
            return None

        retail_vals: List[float] = []
        spec_vals: List[float] = []
        breakdown: Dict[str, int] = {}
        for p in posts:
            src = str(p.get("source") if isinstance(p, dict) else getattr(p, "source", "unknown"))
            txt = str(p.get("text") if isinstance(p, dict) else getattr(p, "text", ""))
            is_spec = bool(p.get("is_specialist") if isinstance(p, dict) else getattr(p, "is_specialist", False))
            breakdown[src] = breakdown.get(src, 0) + 1
            sc = score_financial_text(txt)
            if is_spec or src in ("x_specialist", "google_news", "yfinance_news", "finnhub", "marketaux"):
                spec_vals.append(sc)
            else:
                retail_vals.append(sc)

        r_avg = round(sum(retail_vals) / len(retail_vals), 2) if retail_vals else (
            round(sum(spec_vals) / len(spec_vals), 2) if spec_vals else 0.0
        )
        s_avg = round(sum(spec_vals) / len(spec_vals), 2) if spec_vals else r_avg
        all_vals = retail_vals + spec_vals
        o_avg = round(sum(all_vals) / len(all_vals), 2) if all_vals else 0.0
        if s_avg >= 12.0 and (r_avg <= -5.0 or (s_avg - r_avg) >= 22.0):
            div_flag = "Smart-Money Accumulation"
        elif r_avg >= 20.0 and (s_avg <= 5.0 or (r_avg - s_avg) >= 22.0):
            div_flag = "Crowded Retail Euphoria"
        elif r_avg >= 10.0 and s_avg >= 10.0:
            div_flag = "Aligned Bullish"
        elif r_avg <= -10.0 and s_avg <= -10.0:
            div_flag = "Consensus Bearish"
        else:
            div_flag = "Balanced / Mixed"

        return {
            "retail_sentiment": r_avg,
            "specialist_sentiment": s_avg,
            "overall_sentiment": o_avg,
            "sentiment_velocity_7d": 0.0,
            "post_volume": len(posts),
            "retail_count": len(retail_vals),
            "specialist_count": len(spec_vals),
            "divergence_flag": div_flag,
            "source_breakdown": breakdown,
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

        bundle = self.source_hub.get_sentiment_bundle(sym) or {}
        reach = self.source_hub.get_agent_reach_intel(sym) or {}

        if bundle.get("ledger_id"):
            ledger_ids.append(str(bundle["ledger_id"]))
        for w in bundle.get("warnings") or []:
            warnings.append(str(w))

        telemetry = self._score_bundle(sym, bundle, ctx, warnings)
        if telemetry is not None:
            sources.append("data.sentiment_ingest")
            sources.append("agents.conviction_pipeline.score_dual_lens_sentiment")
        else:
            reason = str(bundle.get("reason") or "no_sentiment_posts")
            warnings.append(f"Sentiment bundle unavailable for {sym} ({reason}).")

        reach_count = int(reach.get("reach_count") or 0)
        reach_sentiment = _safe_float(reach.get("reach_sentiment"))
        reach_available = bool(reach.get("available")) and (reach_count > 0 or reach_sentiment is not None)
        if reach.get("ledger_id"):
            ledger_ids.append(str(reach["ledger_id"]))
        if reach_available:
            sources.append(str(reach.get("source") or "tools.agent_reach_client"))
        else:
            warnings.append(
                f"Agent Reach qualitative channel unavailable ({reach.get('reason') or 'unavailable'})."
            )

        if telemetry is None and not reach_available:
            return _make_finding(
                self.agent_id,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"No dual-lens sentiment posts or Agent Reach signals available for {sym}.",
                metrics={"post_volume": 0, "reach_count": 0},
                sources=sources,
                ledger_ids=ledger_ids,
                warnings=warnings,
            )

        key_points: List[str] = []
        red_flags: List[str] = []
        metrics: Dict[str, Any] = {
            "reach_count": reach_count,
            "reach_sentiment": reach_sentiment,
            "reach_sources": list(reach.get("reach_sources") or [])[:8],
        }

        if telemetry is not None:
            retail_s = float(telemetry["retail_sentiment"])
            spec_s = float(telemetry["specialist_sentiment"])
            overall_s = float(telemetry["overall_sentiment"])
            vel_7d = float(telemetry.get("sentiment_velocity_7d") or 0.0)
            div_flag = str(telemetry.get("divergence_flag") or "Balanced / Mixed")
            post_vol = int(telemetry.get("post_volume") or 0)

            metrics.update(
                {
                    "retail_sentiment": retail_s,
                    "specialist_sentiment": spec_s,
                    "overall_sentiment": overall_s,
                    "sentiment_velocity_7d": vel_7d,
                    "post_volume": post_vol,
                    "retail_count": int(telemetry.get("retail_count") or 0),
                    "specialist_count": int(telemetry.get("specialist_count") or 0),
                    "divergence_flag": div_flag,
                    "source_breakdown": dict(telemetry.get("source_breakdown") or {}),
                }
            )
            key_points.append(
                f"Specialist sentiment {spec_s:+.1f} vs. retail {retail_s:+.1f} (overall {overall_s:+.1f}, n={post_vol})."
            )
            key_points.append(f"Divergence regime: {div_flag} | 7d velocity: {vel_7d:+.1f}.")

            if div_flag in ("Smart-Money Accumulation", "Aligned Bullish"):
                signal: SignalDirection = "bullish"
            elif div_flag == "Consensus Bearish":
                signal = "bearish"
            elif div_flag == "Crowded Retail Euphoria":
                signal = "caution"
                red_flags.append(
                    f"Crowded retail euphoria divergence: retail {retail_s:+.1f} outpaces specialist {spec_s:+.1f}."
                )
            else:
                signal = "neutral"

            status: FindingStatus = "ok" if post_vol >= 3 else "partial"
            vol_conf = min(0.65, 0.25 + 0.04 * min(post_vol, 10))
            spec_bonus = 0.15 if int(telemetry.get("specialist_count") or 0) >= 2 else 0.0
            reach_bonus = 0.10 if reach_available else 0.0
            confidence = min(0.95, vol_conf + spec_bonus + reach_bonus)
            summary = f"{sym} sentiment is {div_flag} (specialist {spec_s:+.1f}, retail {retail_s:+.1f}, 7d Δ {vel_7d:+.1f})."
        else:
            # Only Agent Reach signal is present
            rs = reach_sentiment if reach_sentiment is not None else 0.0
            signal = "bullish" if rs >= 0.20 else ("bearish" if rs <= -0.20 else "neutral")
            status = "partial"
            confidence = 0.35
            key_points.append(f"Agent Reach qualitative sentiment {rs:+.2f} across {reach_count} item(s).")
            summary = f"Partial sentiment for {sym} from Agent Reach only (score {rs:+.2f}, n={reach_count})."

        if reach_available and reach_sentiment is not None:
            key_points.append(f"Agent Reach supplement: {reach_count} items (sentiment {reach_sentiment:+.2f}).")

        l_id = _record_ledger(
            self.ledger,
            tool="market_intelligence.sentiment_analyst",
            inputs={"ticker": sym},
            output={
                "retail_sentiment": metrics.get("retail_sentiment"),
                "specialist_sentiment": metrics.get("specialist_sentiment"),
                "sentiment_velocity_7d": metrics.get("sentiment_velocity_7d"),
                "divergence_flag": metrics.get("divergence_flag"),
                "reach_count": reach_count,
            },
            source="Dual-Lens Sentiment + Agent Reach",
            ticker=sym,
            source_tag="SENTIMENT_INGEST",
            notes=f"Dual-lens sentiment assessment for {sym}",
            payload=metrics,
            input_refs=list(ledger_ids) or None,
        )
        if l_id:
            ledger_ids.append(l_id)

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
# Specialist 3: Stock Movement Analyst (owns `price_return_benchmark`)
# ---------------------------------------------------------------------------
class StockMovementAnalyst:
    """Computes 1M/3M/1Y price returns, 52W range position, and return vs. SPY ONLY.
    Explicitly EXCLUDES volume, RVOL, VWAP, and liquidity analysis.
    """

    agent_id = "stock_movement_analyst"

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
        warnings: List[str] = []
        sources: List[str] = []
        ledger_ids: List[str] = []

        quote = self.source_hub.get_quote(sym) or {}
        snap = self.source_hub.get_fundamental_snapshot(sym) or {}
        spy_batch = self.source_hub.get_quotes_batch(["SPY"]) or {}
        spy_quote = spy_batch.get("SPY") or {}
        ohlcv = self.source_hub.get_ohlcv_history(sym, period="1y", interval="1d") or {}
        spy_ohlcv = self.source_hub.get_ohlcv_history("SPY", period="1y", interval="1d") or {}

        for payload in (quote, snap, ohlcv, spy_ohlcv):
            if isinstance(payload, dict) and payload.get("ledger_id"):
                ledger_ids.append(str(payload["ledger_id"]))

        current_price = _safe_float(quote.get("price")) or _safe_float(snap.get("current_price"))
        bars = ohlcv.get("bars")
        spy_bars = spy_ohlcv.get("bars")

        if current_price is None:
            current_price = _safe_float(ohlcv.get("last_close"))

        if quote.get("available"):
            sources.append(str(quote.get("source") or "tools.data_layer.get_quote"))
        if snap.get("available"):
            sources.append("data.quant_compute.compute_fundamental_snapshot")
        if ohlcv.get("available"):
            sources.append(str(ohlcv.get("source") or "tools.market_data_feed"))
        if spy_quote.get("available"):
            sources.append("tools.data_layer.get_quotes_batch(SPY)")

        ret_1m = _safe_float(snap.get("return_1m_pct"))
        ret_3m = _safe_float(snap.get("return_3m_pct"))
        ret_1y = _safe_float(snap.get("return_1y_pct"))
        if ret_1m is None:
            ret_1m = _compute_trailing_return_from_bars(bars, 21)
        if ret_3m is None:
            ret_3m = _compute_trailing_return_from_bars(bars, 63)
        if ret_1y is None:
            ret_1y = _compute_trailing_return_from_bars(bars, 252)

        hi_52 = _safe_float(snap.get("high_52w"))
        lo_52 = _safe_float(snap.get("low_52w"))
        pct_from_hi = _safe_float(snap.get("pct_from_52w_high"))
        pct_from_lo = _safe_float(snap.get("pct_from_52w_low"))
        range_pos = _safe_float(snap.get("range_52w_position_pct"))
        if hi_52 is None or lo_52 is None or range_pos is None:
            bar_52w = _compute_52w_range_from_bars(bars)
            hi_52 = hi_52 if hi_52 is not None else bar_52w["high_52w"]
            lo_52 = lo_52 if lo_52 is not None else bar_52w["low_52w"]
            pct_from_hi = pct_from_hi if pct_from_hi is not None else bar_52w["pct_from_52w_high"]
            pct_from_lo = pct_from_lo if pct_from_lo is not None else bar_52w["pct_from_52w_low"]
            range_pos = range_pos if range_pos is not None else bar_52w["range_52w_position_pct"]

        day_chg_pct = _safe_float(
            quote.get("change_pct")
            if quote.get("change_pct") is not None
            else (
                quote.get("change_percent")
                if quote.get("change_percent") is not None
                else quote.get("regularMarketChangePercent")
            )
        )
        spy_price = _safe_float(spy_quote.get("price")) or _safe_float(spy_ohlcv.get("last_close"))
        spy_day_chg_pct = _safe_float(
            spy_quote.get("change_pct")
            if spy_quote.get("change_pct") is not None
            else (
                spy_quote.get("change_percent")
                if spy_quote.get("change_percent") is not None
                else spy_quote.get("regularMarketChangePercent")
            )
        )
        spy_ret_1m = _compute_trailing_return_from_bars(spy_bars, 21)
        spy_ret_3m = _compute_trailing_return_from_bars(spy_bars, 63)
        spy_ret_1y = _compute_trailing_return_from_bars(spy_bars, 252)

        rel_day = round(day_chg_pct - spy_day_chg_pct, 2) if (day_chg_pct is not None and spy_day_chg_pct is not None) else None
        rel_1m = round(ret_1m - spy_ret_1m, 2) if (ret_1m is not None and spy_ret_1m is not None) else None
        rel_3m = round(ret_3m - spy_ret_3m, 2) if (ret_3m is not None and spy_ret_3m is not None) else None
        rel_1y = round(ret_1y - spy_ret_1y, 2) if (ret_1y is not None and spy_ret_1y is not None) else None

        has_price_or_ret = (current_price is not None) or any(x is not None for x in (ret_1m, ret_3m, ret_1y))
        if not has_price_or_ret:
            warnings.append(f"Price quote, snapshot, and 1Y OHLCV history unavailable for {sym}.")
            return _make_finding(
                self.agent_id,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"Price return and SPY benchmark data unavailable for {sym}.",
                metrics={"current_price": None, "spy_price": spy_price},
                sources=sources,
                ledger_ids=ledger_ids,
                warnings=warnings,
            )

        if spy_ret_3m is None and spy_price is None:
            warnings.append("SPY benchmark data unavailable; relative return comparison omitted.")
        if ret_1m is None or ret_3m is None or ret_1y is None:
            warnings.append("One or more trailing return horizons (1M/3M/1Y) were unavailable.")

        # Explicitly price-return-only metrics (NO volume/RVOL/liquidity fields)
        metrics: Dict[str, Any] = {
            "current_price": round(current_price, 4) if current_price is not None else None,
            "day_change_pct": round(day_chg_pct, 2) if day_chg_pct is not None else None,
            "return_1m_pct": ret_1m,
            "return_3m_pct": ret_3m,
            "return_1y_pct": ret_1y,
            "high_52w": hi_52,
            "low_52w": lo_52,
            "pct_from_52w_high": pct_from_hi,
            "pct_from_52w_low": pct_from_lo,
            "range_52w_position_pct": range_pos,
            "spy_price": round(spy_price, 4) if spy_price is not None else None,
            "spy_day_change_pct": round(spy_day_chg_pct, 2) if spy_day_chg_pct is not None else None,
            "spy_return_1m_pct": spy_ret_1m,
            "spy_return_3m_pct": spy_ret_3m,
            "spy_return_1y_pct": spy_ret_1y,
            "relative_day_vs_spy_pct": rel_day,
            "relative_return_1m_vs_spy_pct": rel_1m,
            "relative_return_3m_vs_spy_pct": rel_3m,
            "relative_return_1y_vs_spy_pct": rel_1y,
        }

        primary_ret = ret_3m if ret_3m is not None else (ret_1m if ret_1m is not None else ret_1y)
        primary_rel = rel_3m if rel_3m is not None else (rel_1m if rel_1m is not None else rel_1y)
        if primary_ret is not None and primary_ret >= 3.0 and (primary_rel is None or primary_rel >= 0.0):
            signal: SignalDirection = "bullish"
        elif primary_ret is not None and primary_ret <= -3.0 and (primary_rel is None or primary_rel <= 0.0):
            signal = "bearish"
        else:
            signal = "neutral"

        complete_horizons = sum(1 for x in (ret_1m, ret_3m, ret_1y) if x is not None)
        has_benchmark = spy_price is not None or any(x is not None for x in (spy_ret_1m, spy_ret_3m, spy_ret_1y))
        status: FindingStatus = "ok" if (complete_horizons >= 2 and has_benchmark) else "partial"
        confidence = min(0.9, 0.35 + 0.15 * complete_horizons + (0.1 if has_benchmark else 0.0))

        key_points: List[str] = []
        ret_parts = []
        if ret_1m is not None:
            ret_parts.append(f"1M {ret_1m:+.2f}%")
        if ret_3m is not None:
            ret_parts.append(f"3M {ret_3m:+.2f}%")
        if ret_1y is not None:
            ret_parts.append(f"1Y {ret_1y:+.2f}%")
        if ret_parts:
            key_points.append(f"{sym} trailing returns: {', '.join(ret_parts)}.")
        if range_pos is not None:
            key_points.append(
                f"52-week range position: {range_pos:.1f}% (low {lo_52}, high {hi_52})."
            )
        if rel_3m is not None:
            key_points.append(f"3M relative performance vs SPY: {rel_3m:+.2f} pp.")
        elif rel_1m is not None:
            key_points.append(f"1M relative performance vs SPY: {rel_1m:+.2f} pp.")

        red_flags: List[str] = []
        if pct_from_hi is not None and pct_from_hi <= -25.0:
            red_flags.append(f"Significant drawdown: {sym} trades {pct_from_hi:.1f}% below its 52-week high.")

        period_end = str(ohlcv.get("last_bar") or "")[:10] or None
        l_id = _record_ledger(
            self.ledger,
            tool="market_intelligence.stock_movement_analyst",
            inputs={"ticker": sym, "benchmark": "SPY"},
            output={
                "current_price": metrics["current_price"],
                "return_1m_pct": ret_1m,
                "return_3m_pct": ret_3m,
                "return_1y_pct": ret_1y,
                "relative_return_3m_vs_spy_pct": rel_3m,
                "range_52w_position_pct": range_pos,
            },
            source="Quote/Snapshot/1Y OHLCV + SPY Benchmark",
            ticker=sym,
            source_tag="yfinance",
            notes=f"Price return & SPY benchmark analysis for {sym}",
            payload=metrics,
            input_refs=list(ledger_ids) or None,
        )
        if l_id:
            ledger_ids.append(l_id)

        summary = (
            f"{sym} @ ${current_price:.2f}" if current_price is not None else f"{sym}"
        ) + (f" | {', '.join(ret_parts)}" if ret_parts else "") + (
            f" | vs SPY (3M): {rel_3m:+.2f} pp" if rel_3m is not None else ""
        )

        return _make_finding(
            self.agent_id,
            status=status,
            signal=signal,
            confidence=confidence,
            period_end=period_end,
            summary=summary,
            metrics=metrics,
            key_points=key_points,
            red_flags=red_flags,
            sources=sources,
            ledger_ids=ledger_ids,
            warnings=warnings,
        )


# ---------------------------------------------------------------------------
# Specialist 4: News Credibility Analyst (owns `news_source_credibility`)
# ---------------------------------------------------------------------------
class NewsCredibilityAnalyst:
    """Tiers media outlets/domains and flags rumor/spam noise ONLY."""

    agent_id = "news_credibility_analyst"

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger if ledger is not None else source_hub.ledger

    @staticmethod
    def _get_spam_regex() -> re.Pattern[str]:
        try:
            from data.sentiment_ingest import _SPAM_REGEX

            return _SPAM_REGEX
        except Exception:
            return _FALLBACK_SPAM_REGEX

    def _classify_item(
        self,
        outlet: str,
        text: str,
        source_channel: str,
        spam_re: re.Pattern[str],
    ) -> Tuple[str, float, Optional[str]]:
        """Return `(tier_key, score_0_100, optional_flag)`."""
        combined_text = f"{outlet} {text}".strip()
        if combined_text and spam_re.search(combined_text):
            return ("tier_4_spam", 10.0, f"Spam/promotional pattern detected from '{outlet or source_channel}'.")
        if text and _RUMOR_REGEX.search(text):
            return ("tier_4_spam", 20.0, f"Unverified rumor/hype language detected from '{outlet or source_channel}'.")

        outlet_low = (outlet or "").lower()
        if any(tok in outlet_low for tok in _TIER_1_OUTLETS):
            return ("tier_1", 95.0, None)
        if any(tok in outlet_low for tok in _TIER_2_OUTLETS):
            return ("tier_2", 72.0, None)
        if source_channel in ("google_news", "yfinance_news", "finnhub", "marketaux"):
            return ("tier_3", 55.0, None)
        if source_channel in ("reddit", "x_retail"):
            return ("tier_3", 38.0, None)
        return ("tier_3", 45.0, None)

    def analyze(
        self,
        ticker: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> SpecialistFinding:
        sym = _clean_ticker(ticker)
        warnings: List[str] = []
        sources: List[str] = []
        ledger_ids: List[str] = []
        red_flags: List[str] = []

        news_payload = self.source_hub.get_news_articles(sym) or {}
        bundle = self.source_hub.get_sentiment_bundle(sym) or {}
        spam_re = self._get_spam_regex()

        if news_payload.get("ledger_id"):
            ledger_ids.append(str(news_payload["ledger_id"]))
        if bundle.get("ledger_id"):
            ledger_ids.append(str(bundle["ledger_id"]))

        tier_counts = {"tier_1": 0, "tier_2": 0, "tier_3": 0, "tier_4_spam": 0}
        tier_1_outlets: List[str] = []
        scores: List[float] = []

        outlet_pairs = _extract_outlet_names(news_payload)
        if outlet_pairs:
            sources.append(str(news_payload.get("source") or "tools.google_news_scraper"))
            for outlet, txt in outlet_pairs:
                tier, sc, flag = self._classify_item(outlet, txt, "google_news", spam_re)
                tier_counts[tier] += 1
                scores.append(sc)
                if tier == "tier_1":
                    tier_1_outlets.append(outlet)
                if flag:
                    red_flags.append(flag)

        posts = bundle.get("posts") or []
        if posts:
            sources.append("data.sentiment_ingest")
            for p in posts:
                if isinstance(p, dict):
                    outlet = str(p.get("handle_or_outlet") or p.get("author") or "")
                    txt = str(p.get("text") or "")
                    src_ch = str(p.get("source") or "")
                else:
                    outlet = str(getattr(p, "handle_or_outlet", "") or getattr(p, "author", ""))
                    txt = str(getattr(p, "text", ""))
                    src_ch = str(getattr(p, "source", ""))
                tier, sc, flag = self._classify_item(outlet, txt, src_ch, spam_re)
                tier_counts[tier] += 1
                scores.append(sc)
                if tier == "tier_1":
                    tier_1_outlets.append(outlet)
                if flag:
                    red_flags.append(flag)

        # Inspect SourceStatus objects for degraded primary feeds
        source_statuses = bundle.get("source_statuses") or []
        unhealthy_feeds: List[str] = []
        for ss in source_statuses:
            if isinstance(ss, dict):
                if not ss.get("ok", True):
                    unhealthy_feeds.append(str(ss.get("source") or "unknown"))
            elif not getattr(ss, "ok", True):
                unhealthy_feeds.append(str(getattr(ss, "source", "unknown")))
        if unhealthy_feeds:
            warnings.append(f"Degraded ingestion sources reported: {', '.join(_dedupe(unhealthy_feeds))}.")

        if not scores:
            warnings.append(f"No media outlets or social posts available to audit credibility for {sym}.")
            return _make_finding(
                self.agent_id,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"News source credibility unavailable for {sym} (no outlets/posts observed).",
                metrics={
                    "credibility_score": None,
                    "tier_counts": tier_counts,
                    "tier_1_share_pct": None,
                    "spam_or_rumor_count": 0,
                    "evaluated_items": 0,
                    "corroborated_primary_sources": [],
                },
                sources=sources,
                ledger_ids=ledger_ids,
                warnings=warnings,
            )

        total = len(scores)
        cred_score = round(sum(scores) / total, 2)
        t1_share = round((tier_counts["tier_1"] / total) * 100.0, 2)
        spam_count = tier_counts["tier_4_spam"]
        unique_t1 = _dedupe(tier_1_outlets, limit=10)

        if cred_score >= 75.0 and spam_count == 0:
            signal: SignalDirection = "bullish"
        elif cred_score < 45.0 or spam_count >= 2:
            signal = "caution"
            if cred_score < 45.0:
                red_flags.append(f"Low average source credibility ({cred_score:.1f}/100) for {sym}.")
        else:
            signal = "neutral"

        if spam_count > 0:
            red_flags.append(f"{spam_count} item(s) matched spam/rumor patterns and were heavily downweighted.")

        status: FindingStatus = "ok" if total >= 3 else "partial"
        confidence = min(0.92, 0.35 + 0.05 * min(total, 10) + (0.07 if unique_t1 else 0.0))

        metrics: Dict[str, Any] = {
            "credibility_score": cred_score,
            "tier_counts": tier_counts,
            "tier_1_share_pct": t1_share,
            "spam_or_rumor_count": spam_count,
            "evaluated_items": total,
            "corroborated_primary_sources": unique_t1,
            "unhealthy_ingestion_sources": _dedupe(unhealthy_feeds, limit=10),
        }
        key_points = [
            f"Weighted credibility score: {cred_score:.1f}/100 across {total} source item(s).",
            f"Tier mix — T1: {tier_counts['tier_1']}, T2: {tier_counts['tier_2']}, T3: {tier_counts['tier_3']}, T4/Spam: {spam_count}.",
        ]
        if unique_t1:
            key_points.append(f"Tier-1 corroboration: {', '.join(unique_t1[:5])}.")

        l_id = _record_ledger(
            self.ledger,
            tool="market_intelligence.news_credibility_analyst",
            inputs={"ticker": sym},
            output={
                "credibility_score": cred_score,
                "tier_counts": tier_counts,
                "spam_or_rumor_count": spam_count,
            },
            source="Tiered Outlet Registry + _SPAM_REGEX",
            ticker=sym,
            source_tag="SENTIMENT_INGEST",
            notes=f"Source credibility audit for {sym} ({cred_score:.1f}/100)",
            payload=metrics,
            input_refs=list(ledger_ids) or None,
        )
        if l_id:
            ledger_ids.append(l_id)

        summary = (
            f"Source credibility {cred_score:.1f}/100 for {sym} "
            f"(T1 share {t1_share:.1f}%, {spam_count} spam/rumor flag(s))."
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
# Specialist 5: Market Impact Analyst (owns `catalyst_materiality`)
# ---------------------------------------------------------------------------
class MarketImpactAnalyst:
    """Classifies corporate catalysts and estimates expected materiality/direction ONLY."""

    agent_id = "market_impact_analyst"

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
        warnings: List[str] = []
        sources: List[str] = []
        ledger_ids: List[str] = []

        news_payload = self.source_hub.get_news_articles(sym) or {}
        if news_payload.get("ledger_id"):
            ledger_ids.append(str(news_payload["ledger_id"]))

        headlines = _extract_headline_texts(news_payload)
        pre_tagged_catalysts = [
            str(c).strip().upper()
            for c in (news_payload.get("catalysts") or [])
            if str(c).strip()
        ]
        if not headlines and not pre_tagged_catalysts:
            warnings.append(f"No headlines or catalysts available for materiality analysis of {sym}.")
            return _make_finding(
                self.agent_id,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"Catalyst materiality unavailable for {sym} (no headlines).",
                metrics={
                    "materiality_score": None,
                    "catalyst_counts": {},
                    "dominant_catalysts": [],
                    "catalyst_direction": "unknown",
                },
                sources=sources,
                ledger_ids=ledger_ids,
                warnings=warnings,
            )

        sources.append(str(news_payload.get("source") or "tools.google_news_scraper"))

        catalyst_counts: Dict[str, int] = {}
        agg_bias: Optional[str] = None
        agg_sent: Optional[float] = _safe_float(news_payload.get("news_sentiment"))

        try:
            from tools.google_news_scraper import (
                Article,
                aggregate_ticker_news_signals,
                classify_catalysts,
                score_headline_sentiment,
            )

            article_objs: List[Article] = []
            for h in headlines:
                tags = classify_catalysts(h)
                for tag in tags:
                    catalyst_counts[tag] = catalyst_counts.get(tag, 0) + 1
                article_objs.append(
                    Article(
                        title=h,
                        tickers=[sym],
                        catalysts=tags,
                        sentiment_score=score_headline_sentiment(h),
                        scrape_method="news_division",
                    )
                )
            if article_objs:
                agg_map = aggregate_ticker_news_signals(article_objs)
                sym_sig = agg_map.get(sym) or {}
                agg_bias = str(sym_sig.get("news_bias") or "").upper() or None
                if agg_sent is None:
                    agg_sent = _safe_float(sym_sig.get("news_sentiment"))
                sources.append("tools.google_news_scraper.classify_catalysts")
                sources.append("tools.google_news_scraper.aggregate_ticker_news_signals")
        except Exception as exc:
            warnings.append(f"Catalyst classifier fallback used ({str(exc)[:120]}).")

        # Merge any pre-tagged catalysts from upstream payload without double-counting already observed keys
        for tag in pre_tagged_catalysts:
            if tag not in catalyst_counts:
                catalyst_counts[tag] = 1

        if not agg_bias:
            raw_bias = str(news_payload.get("news_bias") or "").upper()
            agg_bias = raw_bias if raw_bias and raw_bias != "UNKNOWN" else None

        sorted_cats = sorted(
            catalyst_counts.items(),
            key=lambda kv: (kv[1] * _CATALYST_WEIGHTS.get(kv[0], 10.0), kv[1]),
            reverse=True,
        )
        dominant = [k for k, _ in sorted_cats[:5]]
        risk_cats = [k for k in dominant if k in _NEGATIVE_CATALYSTS]
        upside_cats = [k for k in dominant if k in _POSITIVE_BIAS_CATALYSTS]

        raw_mat = 0.0
        for cat, cnt in catalyst_counts.items():
            base_w = _CATALYST_WEIGHTS.get(cat, 10.0)
            # Diminishing marginal materiality for repeated mentions of the same catalyst class
            raw_mat += base_w * (1.0 + 0.35 * min(cnt - 1, 3))
        materiality_score = round(min(100.0, raw_mat), 2)

        # Estimate directional catalyst impulse
        if risk_cats and (agg_bias == "BEARISH_NEWS" or (agg_sent is not None and agg_sent <= -0.15)):
            signal: SignalDirection = "bearish"
            direction = "negative"
        elif agg_bias == "BEARISH_NEWS" or (agg_sent is not None and agg_sent <= -0.20):
            signal = "bearish"
            direction = "negative"
        elif agg_bias == "BULLISH_NEWS" or (agg_sent is not None and agg_sent >= 0.20):
            signal = "bullish"
            direction = "positive"
        elif risk_cats and materiality_score >= 30.0:
            signal = "caution"
            direction = "mixed_downside_risk"
        else:
            signal = "neutral"
            direction = "neutral"

        red_flags: List[str] = []
        if "LITIGATION_RISK" in catalyst_counts:
            red_flags.append(
                f"Litigation/restructuring catalyst detected ({catalyst_counts['LITIGATION_RISK']} mention(s))."
            )
        if "REGULATORY" in catalyst_counts:
            red_flags.append(
                f"Regulatory/antitrust catalyst detected ({catalyst_counts['REGULATORY']} mention(s))."
            )

        status: FindingStatus = "ok" if headlines else "partial"
        confidence = min(0.9, 0.35 + 0.08 * min(len(catalyst_counts), 4) + 0.04 * min(len(headlines), 6))

        key_points: List[str] = []
        if dominant:
            key_points.append(
                f"Dominant catalysts: {', '.join(f'{k} ({catalyst_counts[k]})' for k in dominant)}."
            )
        else:
            key_points.append("No high-materiality corporate catalyst tags triggered in current headlines.")
        key_points.append(
            f"Estimated catalyst materiality: {materiality_score:.1f}/100 (direction: {direction})."
        )

        metrics: Dict[str, Any] = {
            "materiality_score": materiality_score,
            "catalyst_counts": catalyst_counts,
            "dominant_catalysts": dominant,
            "risk_catalysts": risk_cats,
            "upside_catalysts": upside_cats,
            "catalyst_direction": direction,
            "headlines_evaluated": len(headlines),
            "news_bias_signal": agg_bias or "UNKNOWN",
        }

        l_id = _record_ledger(
            self.ledger,
            tool="market_intelligence.market_impact_analyst",
            inputs={"ticker": sym, "headlines_evaluated": len(headlines)},
            output={
                "materiality_score": materiality_score,
                "dominant_catalysts": dominant,
                "catalyst_direction": direction,
            },
            source="google_news_scraper.classify_catalysts",
            ticker=sym,
            source_tag="GOOGLE_NEWS",
            notes=f"Catalyst materiality assessment for {sym} ({materiality_score:.1f}/100)",
            payload=metrics,
            input_refs=list(ledger_ids) or None,
        )
        if l_id:
            ledger_ids.append(l_id)

        summary = (
            f"Catalyst materiality {materiality_score:.1f}/100 for {sym} ({direction})"
            + (f" — top: {', '.join(dominant[:3])}." if dominant else ".")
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
# Division 1 Lead: Market News Research Lead
# ---------------------------------------------------------------------------
class MarketNewsResearchLead:
    """Synthesizes Division 1 specialists with credibility-weighted news impulse."""

    agent_id = "market_news_research_lead"
    division_id = "market_news"

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger if ledger is not None else source_hub.ledger
        self.specialists = [
            NewsResearchAnalyst(source_hub=source_hub, ledger=self.ledger),
            SentimentAnalyst(source_hub=source_hub, ledger=self.ledger),
            StockMovementAnalyst(source_hub=source_hub, ledger=self.ledger),
            NewsCredibilityAnalyst(source_hub=source_hub, ledger=self.ledger),
            MarketImpactAnalyst(source_hub=source_hub, ledger=self.ledger),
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
        by_id = {f.agent_id: f for f in findings}

        # Credibility multiplier weights news-derived directional specialists
        cred_f = by_id.get("news_credibility_analyst")
        cred_raw = _safe_float((cred_f.metrics if cred_f else {}).get("credibility_score"))
        cred_factor = max(0.35, min(1.0, cred_raw / 100.0)) if cred_raw is not None else 0.70

        # Base component weights across directional specialists
        base_weights = {
            "sentiment_analyst": 0.35 * cred_factor,
            "market_impact_analyst": 0.30 * cred_factor,
            "stock_movement_analyst": 0.25,
            "news_credibility_analyst": 0.10,
            "news_research_analyst": 0.0,  # Factual timeline only
        }

        weighted_sum = 0.0
        weight_total = 0.0
        conf_values: List[float] = []
        for f in findings:
            if f.status == "data_unavailable":
                continue
            conf_values.append(f.confidence)
            w = base_weights.get(f.agent_id, 0.0)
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
            elif cred_f and cred_f.signal == "caution":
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
            tool="market_intelligence.market_news_research_lead",
            inputs={"ticker": sym, "credibility_factor": round(cred_factor, 3)},
            output={
                "status": div_status,
                "signal": div_signal,
                "score": div_score,
                "confidence": div_conf,
                "available_specialists": available_count,
            },
            source="Division 1 Market News Synthesis",
            ticker=sym,
            source_tag="GOOGLE_NEWS",
            notes=f"Credibility-weighted Market News synthesis for {sym}",
            payload={
                "division_id": self.division_id,
                "ticker": sym,
                "status": div_status,
                "signal": div_signal,
                "score": div_score,
                "confidence": div_conf,
                "credibility_factor": round(cred_factor, 3),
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
            f"Market News Division ({sym}): status={div_status}, signal={div_signal}, "
            f"score={div_score:.1f}/100 (credibility weight {cred_factor:.2f}, "
            f"{available_count}/{len(findings)} specialists reporting)."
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
