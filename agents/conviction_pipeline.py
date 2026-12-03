"""
agents/conviction_pipeline.py - Multi-Agent Public Sentiment & Investment Conviction Pipeline
Uses zero-RAM VADER + financial lexicon for bulk scoring (Streamlit Cloud RAM-safe, no torch/transformers)
and reuses the repo's configured LLM client (NVIDIA NIM primary, Gemini backup, deterministic fallback)
with strict Pydantic v2 validation across all 4 stages:
  Stage 1: Dual-Lens Sentiment & 7-Day Velocity Scorer
  Stage 2: Catalyst & Narrative Extractor (LLM)
  Stage 3: Adversarial Bull vs. Bear Red-Team Debate (LLM + quant_compute cross-check)
  Stage 4: Investment Committee Synthesizer (validated InvestmentVerdict)
"""

from __future__ import annotations

import datetime
import json
import math
import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator
from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

from data.quant_compute import FundamentalSnapshot, compute_fundamental_snapshot
from data.sentiment_ingest import (
    DEFAULT_DB_PATH,
    IngestionBundle,
    SocialPost,
    SourceStatus,
    get_sentiment_history,
    ingest_ticker_sentiment,
    record_sentiment_snapshot,
)
from data.signal_ledger import record_signal_from_report
from tools.ledger import ProvenanceLedger
from tools.nvidia_client import NvidiaNimClient


# -----------------------------------------------------------------------------
# Zero-RAM Financial VADER Lexicon (No torch / no FinBERT weights in memory)
# -----------------------------------------------------------------------------
_PHRASE_REPLACEMENTS = {
    "guidance raise": "guidance_raise",
    "raised guidance": "guidance_raise",
    "raise guidance": "guidance_raise",
    "margin expansion": "margin_expansion",
    "expanding margins": "margin_expansion",
    "priced in": "priced_in",
    "guidance cut": "guidance_cut",
    "cut guidance": "guidance_cut",
    "lowered guidance": "guidance_cut",
    "margin compression": "margin_compression",
    "short squeeze": "short_squeeze",
    "short report": "short_report",
    "beat expectations": "earnings_beat",
    "earnings beat": "earnings_beat",
    "earnings miss": "earnings_miss",
    "free cash flow": "fcf_strength",
}

FINANCIAL_LEXICON_UPDATES: Dict[str, float] = {
    "beat": 2.3,
    "earnings_beat": 2.8,
    "guidance_raise": 3.0,
    "margin_expansion": 2.5,
    "fcf_strength": 1.6,
    "undervalued": 2.1,
    "accumulate": 1.8,
    "accumulating": 1.9,
    "upgrade": 2.2,
    "upgraded": 2.2,
    "outperform": 2.1,
    "overweight": 1.8,
    "tailwind": 1.7,
    "tailwinds": 1.7,
    "backlog": 1.4,
    "buyback": 1.6,
    "breakout": 1.8,
    "bullish": 2.3,
    "moat": 1.6,
    "short_squeeze": 1.5,
    "dilution": -2.7,
    "dilutive": -2.6,
    "downgrade": -2.4,
    "downgraded": -2.4,
    "underperform": -2.2,
    "bagholder": -2.5,
    "bagholders": -2.5,
    "priced_in": -1.6,
    "guidance_cut": -3.1,
    "margin_compression": -2.5,
    "miss": -2.2,
    "earnings_miss": -2.8,
    "overvalued": -2.2,
    "headwind": -1.7,
    "headwinds": -1.7,
    "bearish": -2.3,
    "short_report": -2.6,
    "fraud": -3.4,
    "lawsuit": -2.1,
    "bubble": -1.9,
    "selloff": -2.1,
    "crash": -2.6,
}

_ANALYZER: Optional[SentimentIntensityAnalyzer] = None


def get_financial_vader() -> SentimentIntensityAnalyzer:
    """Return singleton VADER analyzer patched with institutional financial lexicon."""
    global _ANALYZER
    if _ANALYZER is None:
        analyzer = SentimentIntensityAnalyzer()
        analyzer.lexicon.update(FINANCIAL_LEXICON_UPDATES)
        _ANALYZER = analyzer
    return _ANALYZER


def score_financial_text(text: str) -> float:
    """Score normalized financial text on [-100.0, +100.0] using boosted VADER."""
    norm = (text or "").lower()
    for phrase, token in _PHRASE_REPLACEMENTS.items():
        if phrase in norm:
            norm = norm.replace(phrase, token)
    scores = get_financial_vader().polarity_scores(norm)
    return round(float(scores.get("compound", 0.0)) * 100.0, 2)


# -----------------------------------------------------------------------------
# Strict Pydantic v2 Schemas
# -----------------------------------------------------------------------------
DivergenceLabel = Literal[
    "Smart-Money Accumulation",
    "Crowded Retail Euphoria",
    "Consensus Bearish",
    "Aligned Bullish",
    "Balanced / Mixed",
]

CatalystCategory = Literal[
    "Earnings",
    "Product/AI",
    "Macro/Rates",
    "M&A",
    "Regulatory/Legal",
]

StanceLabel = Literal[
    "High-Conviction Buy",
    "Accumulate / Watchlist",
    "Neutral",
    "Crowded Risk / Avoid",
]


class ScoredPostSummary(BaseModel):
    source: str
    handle_or_outlet: str
    text: str
    url: str = ""
    published_at: str = ""
    sentiment_score: float
    engagement_score: float = 0.0
    is_specialist: bool = False


class SentimentTelemetry(BaseModel):
    retail_sentiment: float = Field(ge=-100.0, le=100.0)
    specialist_sentiment: float = Field(ge=-100.0, le=100.0)
    overall_sentiment: float = Field(ge=-100.0, le=100.0)
    sentiment_velocity_7d: float = 0.0
    post_volume: int = 0
    retail_count: int = 0
    specialist_count: int = 0
    divergence_flag: DivergenceLabel = "Balanced / Mixed"
    source_breakdown: Dict[str, int] = Field(default_factory=dict)
    top_bullish_posts: List[ScoredPostSummary] = Field(default_factory=list)
    top_bearish_posts: List[ScoredPostSummary] = Field(default_factory=list)


class CatalystItem(BaseModel):
    category: CatalystCategory = "Earnings"
    headline: str
    sentiment_impact: Literal["Bullish", "Bearish", "Mixed"] = "Mixed"
    citation: str
    summary: str

    @field_validator("category", mode="before")
    @classmethod
    def _coerce_category(cls, v: Any) -> str:
        raw = str(v or "").strip().lower()
        if "earn" in raw or "guidance" in raw or "rev" in raw:
            return "Earnings"
        if "prod" in raw or "ai" in raw or "tech" in raw or "chip" in raw:
            return "Product/AI"
        if "macro" in raw or "rate" in raw or "fed" in raw or "tarif" in raw:
            return "Macro/Rates"
        if "m&a" in raw or "acqui" in raw or "merger" in raw or "deal" in raw:
            return "M&A"
        if "reg" in raw or "legal" in raw or "antitrust" in raw or "sec" in raw:
            return "Regulatory/Legal"
        return "Earnings"

    @field_validator("sentiment_impact", mode="before")
    @classmethod
    def _coerce_impact(cls, v: Any) -> str:
        raw = str(v or "").strip().lower()
        if "bull" in raw or "pos" in raw:
            return "Bullish"
        if "bear" in raw or "neg" in raw or "risk" in raw:
            return "Bearish"
        return "Mixed"


class CatalystExtractionResult(BaseModel):
    catalysts: List[CatalystItem] = Field(default_factory=list)
    dominant_narrative: str = ""


class RedTeamDebate(BaseModel):
    bull_thesis_points: List[str] = Field(default_factory=list)
    bear_thesis_points: List[str] = Field(default_factory=list)
    valuation_reality_checks: List[str] = Field(default_factory=list)
    narrative_vs_fundamentals_gap: str = ""


class SideCase(BaseModel):
    probability_pct: int = Field(ge=0, le=100)
    arguments: List[str] = Field(default_factory=list)


class InvestmentVerdict(BaseModel):
    conviction_score: int = Field(ge=0, le=100)
    stance: StanceLabel = "Neutral"
    executive_thesis: List[str] = Field(default_factory=list)
    bull_case: SideCase
    bear_case: SideCase
    invalidation_triggers: List[str] = Field(default_factory=list)
    citations: List[str] = Field(default_factory=list)

    @field_validator("stance", mode="before")
    @classmethod
    def _coerce_stance(cls, v: Any) -> str:
        raw = str(v or "").strip().lower()
        if "high" in raw and "buy" in raw:
            return "High-Conviction Buy"
        if "accum" in raw or "watch" in raw or "buy" in raw:
            return "Accumulate / Watchlist"
        if "avoid" in raw or "crowd" in raw or "sell" in raw or "risk" in raw:
            return "Crowded Risk / Avoid"
        return "Neutral"


class ConvictionReport(BaseModel):
    """Complete end-to-end output combining data, quant cross-check, debate, verdict & history."""

    ticker: str
    company_name: str
    generated_at: str = Field(
        default_factory=lambda: datetime.datetime.now(datetime.timezone.utc).isoformat()
    )
    llm_model_used: str = "deterministic-quant"
    ai_generated: bool = False
    cache_hit: bool = False
    fundamentals: FundamentalSnapshot
    sentiment: SentimentTelemetry
    catalysts: CatalystExtractionResult
    debate: RedTeamDebate
    verdict: InvestmentVerdict
    source_statuses: List[SourceStatus] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    history: List[Dict[str, Any]] = Field(default_factory=list)


# -----------------------------------------------------------------------------
# LLM JSON Transport Helper (NVIDIA NIM primary -> Gemini backup -> Deterministic)
# -----------------------------------------------------------------------------
def _extract_json_block(raw_text: str) -> Optional[Dict[str, Any]]:
    """Robustly extract first valid JSON object from LLM response text."""
    if not raw_text:
        return None
    cleaned = raw_text.strip()
    # Strip markdown code fences
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    else:
        brace_start = cleaned.find("{")
        brace_end = cleaned.rfind("}")
        if brace_start != -1 and brace_end > brace_start:
            cleaned = cleaned[brace_start : brace_end + 1]
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _call_structured_llm(
    system_prompt: str,
    user_prompt: str,
    ticker: str,
    task_label: str,
    ledger: Optional[ProvenanceLedger] = None,
    prefer_fast_model: bool = False,
) -> tuple[Optional[Dict[str, Any]], str, bool]:
    """
    Query repo's NVIDIA NIM client first, then optional Gemini backup,
    returning `(parsed_json_dict, model_name, ai_generated)`.
    Uses fast single-pass key failover (max 2 keys, max_retries=0, 15s timeout) so Streamlit UI stays responsive.
    """
    try:
        nim = NvidiaNimClient(timeout=15, max_retries=0)
        if nim.is_configured():
            from openai import OpenAI

            fast_model = "poolside/laguna-xs-2.1"
            flagship_model = nim.default_model or "nvidia/nemotron-3-ultra-550b-a55b"
            model_candidates = [fast_model, flagship_model] if prefer_fast_model else [flagship_model, fast_model]
            seen_models: List[str] = []
            for chosen_m in model_candidates:
                if not chosen_m or chosen_m in seen_models:
                    continue
                seen_models.append(chosen_m)
                for _ in range(min(2, len(nim.api_keys))):
                    key = nim.api_key
                    try:
                        client = OpenAI(base_url=nim.base_url, api_key=key, timeout=15.0, max_retries=0)
                        extra_body = {"chat_template_kwargs": {"enable_thinking": False}} if "nemotron" in chosen_m.lower() else {}
                        kwargs: Dict[str, Any] = {
                            "model": chosen_m,
                            "messages": [
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": user_prompt},
                            ],
                            "temperature": 0.15,
                            "max_tokens": 1100,
                            "stream": False,
                        }
                        if extra_body:
                            kwargs["extra_body"] = extra_body
                        comp = client.chat.completions.create(**kwargs)
                        content = (comp.choices[0].message.content or "").strip() if comp.choices else ""
                        parsed = _extract_json_block(content)
                        if parsed:
                            if ledger is not None:
                                ledger.record(
                                    tool="nvidia.nim.structured_json",
                                    ticker=ticker,
                                    inputs={"model": chosen_m, "task": task_label},
                                    output=content[:220],
                                    raw_value=content,
                                    source=f"NVIDIA NIM ({chosen_m})",
                                    source_tag="NVIDIA_NIM_INFERENCE",
                                )
                            return parsed, chosen_m, True
                        break  # Response succeeded without JSON -> try next model
                    except Exception as exc:
                        err_txt = str(exc)
                        if any(code in err_txt for code in ("400", "404", "410", "422")):
                            break  # Model-level error -> move to next model candidate
                        nim.rotate_key()
    except Exception:
        pass

    gemini_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if gemini_key:
        try:
            from google import genai
            client = genai.Client(api_key=gemini_key)
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=f"{system_prompt}\n\n{user_prompt}",
            )
            parsed = _extract_json_block(getattr(resp, "text", "") or "")
            if parsed:
                return parsed, "gemini-2.5-flash", True
        except Exception:
            pass

    try:
        from tools.vercel_gateway import VercelAiGatewayClient
        vg = VercelAiGatewayClient(timeout=18.0)
        if vg.is_configured():
            vg_res = vg.chat_completion(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.15,
                max_tokens=1000,
                ledger=ledger,
                ticker=ticker,
                task_label=task_label,
            )
            if vg_res.get("ok"):
                parsed = _extract_json_block(vg_res.get("content", ""))
                if parsed:
                    return parsed, f"vercel:{vg_res['model']}", True
    except Exception:
        pass

    return None, "deterministic-quant", False


# -----------------------------------------------------------------------------
# Stage 1: Dual-Lens Sentiment & Velocity Scorer
# -----------------------------------------------------------------------------
def score_dual_lens_sentiment(
    bundle: IngestionBundle,
    db_path=DEFAULT_DB_PATH,
) -> SentimentTelemetry:
    """
    Compute retail (-100..+100), specialist (-100..+100), overall sentiment,
    7-day sentiment velocity, and institutional divergence flags cleanly in Python.
    """
    retail_items: List[tuple[float, float]] = []
    specialist_items: List[tuple[float, float]] = []
    scored_posts: List[ScoredPostSummary] = []
    breakdown: Dict[str, int] = {}

    for p in bundle.posts:
        breakdown[p.source] = breakdown.get(p.source, 0) + 1
        s_score = score_financial_text(p.text)
        weight = 1.0 + math.log1p(max(0.0, p.engagement_score)) * 0.25

        if p.is_specialist or p.source in ("x_specialist", "google_news", "yfinance_news", "finnhub", "marketaux"):
            specialist_items.append((s_score, weight))
        else:
            retail_items.append((s_score, weight))

        scored_posts.append(
            ScoredPostSummary(
                source=p.source,
                handle_or_outlet=p.handle_or_outlet,
                text=p.text,
                url=p.url,
                published_at=p.published_at,
                sentiment_score=s_score,
                engagement_score=p.engagement_score,
                is_specialist=p.is_specialist,
            )
        )

    def _weighted_avg(items: List[tuple[float, float]]) -> float:
        if not items:
            return 0.0
        tot_w = sum(w for _, w in items)
        return round(sum(s * w for s, w in items) / tot_w, 2) if tot_w > 0 else 0.0

    retail_sent = _weighted_avg(retail_items) if retail_items else _weighted_avg(specialist_items)
    specialist_sent = _weighted_avg(specialist_items) if specialist_items else retail_sent
    all_items = retail_items + specialist_items
    overall_sent = _weighted_avg(all_items)

    # Divergence classification
    if specialist_sent >= 12.0 and (retail_sent <= -5.0 or (specialist_sent - retail_sent) >= 22.0):
        div_flag: DivergenceLabel = "Smart-Money Accumulation"
    elif retail_sent >= 20.0 and (specialist_sent <= 5.0 or (retail_sent - specialist_sent) >= 22.0):
        div_flag = "Crowded Retail Euphoria"
    elif retail_sent >= 10.0 and specialist_sent >= 10.0:
        div_flag = "Aligned Bullish"
    elif retail_sent <= -10.0 and specialist_sent <= -10.0:
        div_flag = "Consensus Bearish"
    else:
        div_flag = "Balanced / Mixed"

    # Compute 7-day velocity from prior recorded snapshots
    prior_hist = get_sentiment_history(bundle.ticker, limit=30, db_path=db_path)
    velocity_7d = 0.0
    if prior_hist:
        target_cutoff = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
        baseline_candidates = [h for h in prior_hist if str(h.get("date", "")) <= target_cutoff]
        ref_row = baseline_candidates[-1] if baseline_candidates else prior_hist[0]
        if ref_row and str(ref_row.get("date", "")) != datetime.date.today().isoformat():
            prev_composite = 0.5 * (float(ref_row["retail_sentiment"]) + float(ref_row["specialist_sentiment"]))
            curr_composite = 0.5 * (retail_sent + specialist_sent)
            velocity_7d = round(curr_composite - prev_composite, 2)

    bull_sorted = sorted(
        [sp for sp in scored_posts if sp.sentiment_score > 0],
        key=lambda x: (x.sentiment_score * (1.0 + math.log1p(max(0.0, x.engagement_score)))),
        reverse=True,
    )[:5]
    bear_sorted = sorted(
        [sp for sp in scored_posts if sp.sentiment_score < 0],
        key=lambda x: (abs(x.sentiment_score) * (1.0 + math.log1p(max(0.0, x.engagement_score)))),
        reverse=True,
    )[:5]

    return SentimentTelemetry(
        retail_sentiment=max(-100.0, min(100.0, retail_sent)),
        specialist_sentiment=max(-100.0, min(100.0, specialist_sent)),
        overall_sentiment=max(-100.0, min(100.0, overall_sent)),
        sentiment_velocity_7d=velocity_7d,
        post_volume=len(bundle.posts),
        retail_count=len(retail_items),
        specialist_count=len(specialist_items),
        divergence_flag=div_flag,
        source_breakdown=breakdown,
        top_bullish_posts=bull_sorted,
        top_bearish_posts=bear_sorted,
    )


def _format_posts_for_prompt(bundle: IngestionBundle, telemetry: SentimentTelemetry, max_posts: int = 24) -> str:
    ranked = sorted(bundle.posts, key=lambda p: (p.is_specialist, p.engagement_score), reverse=True)[:max_posts]
    lines = []
    for p in ranked:
        tag = "SPECIALIST" if p.is_specialist else "RETAIL"
        date_short = str(p.published_at)[:16] if p.published_at else "Recent"
        lines.append(f"[{tag} | {p.handle_or_outlet} | {date_short}]: {p.text}")
    return "\n".join(lines) if lines else "No social or news posts retrieved."


# -----------------------------------------------------------------------------
# Stages 2, 3, 4: Structured LLM Reasoning & Deterministic Fallback
# -----------------------------------------------------------------------------
def _extract_catalysts_stage(
    ticker: str,
    company_name: str,
    bundle: IngestionBundle,
    telemetry: SentimentTelemetry,
    ledger: ProvenanceLedger,
) -> tuple[CatalystExtractionResult, str, bool]:
    posts_context = _format_posts_for_prompt(bundle, telemetry, max_posts=24)
    system_prompt = (
        "You are an institutional equity catalyst analyst. Return STRICT JSON only (no markdown outside JSON). "
        "Synthesize posts into structured market drivers with exact citations from the provided text."
    )
    user_prompt = (
        f"Company: {company_name} ({ticker})\n"
        f"Retail Sentiment: {telemetry.retail_sentiment:+.1f} | Specialist Sentiment: {telemetry.specialist_sentiment:+.1f} | Divergence: {telemetry.divergence_flag}\n\n"
        f"Top Social & News Posts:\n{posts_context}\n\n"
        "Return a JSON object matching this exact schema:\n"
        '{"dominant_narrative": "one concise sentence", "catalysts": ['
        '{"category": "Earnings|Product/AI|Macro/Rates|M&A|Regulatory/Legal", '
        '"headline": "short title", '
        '"sentiment_impact": "Bullish|Bearish|Mixed", '
        '"citation": "@handle or Outlet (Date)", '
        '"summary": "1-2 sentence explanation"}'
        "]} (Include 3 to 5 distinct catalysts.)"
    )
    raw_json, model_used, ai_ok = _call_structured_llm(system_prompt, user_prompt, ticker, "catalyst_extraction", ledger, prefer_fast_model=True)
    if raw_json:
        try:
            validated = CatalystExtractionResult.model_validate(raw_json)
            if validated.catalysts:
                return validated, model_used, ai_ok
        except Exception:
            pass

    # Deterministic catalyst builder from scored posts
    fallback_cats: List[CatalystItem] = []
    sample_posts = (telemetry.top_bullish_posts[:3] + telemetry.top_bearish_posts[:2]) or [
        ScoredPostSummary(
            source=p.source,
            handle_or_outlet=p.handle_or_outlet,
            text=p.text,
            published_at=p.published_at,
            sentiment_score=score_financial_text(p.text),
        )
        for p in bundle.posts[:4]
    ]
    for sp in sample_posts[:4]:
        txt_l = sp.text.lower()
        cat: CatalystCategory = "Earnings"
        if any(k in txt_l for k in ("ai", "gpu", "chip", "launch", "product", "cloud", "model")):
            cat = "Product/AI"
        elif any(k in txt_l for k in ("fed", "rate", "yield", "inflation", "tariff", "macro")):
            cat = "Macro/Rates"
        elif any(k in txt_l for k in ("acqui", "merger", "buyout", "deal")):
            cat = "M&A"
        elif any(k in txt_l for k in ("sec", "antitrust", "doj", "lawsuit", "regulat", "probe")):
            cat = "Regulatory/Legal"

        impact: Literal["Bullish", "Bearish", "Mixed"] = (
            "Bullish" if sp.sentiment_score >= 10 else ("Bearish" if sp.sentiment_score <= -10 else "Mixed")
        )
        date_tag = str(sp.published_at)[:10] if sp.published_at else datetime.date.today().isoformat()
        fallback_cats.append(
            CatalystItem(
                category=cat,
                headline=sp.text[:85] + ("..." if len(sp.text) > 85 else ""),
                sentiment_impact=impact,
                citation=f"{sp.handle_or_outlet} ({date_tag})",
                summary=sp.text[:220],
            )
        )

    if not fallback_cats:
        fallback_cats.append(
            CatalystItem(
                category="Earnings",
                headline=f"{ticker} Core Fundamental Monitoring",
                sentiment_impact="Mixed",
                citation=f"yfinance Market Data ({datetime.date.today().isoformat()})",
                summary=f"Insufficient social feed density; evaluating {ticker} directly via audited market fundamentals.",
            )
        )

    return (
        CatalystExtractionResult(
            catalysts=fallback_cats,
            dominant_narrative=(
                f"{ticker} reflects {telemetry.divergence_flag} positioning across {telemetry.post_volume} tracked posts/articles."
            ),
        ),
        "deterministic-quant",
        False,
    )


def _red_team_debate_stage(
    fundamentals: FundamentalSnapshot,
    telemetry: SentimentTelemetry,
    catalysts: CatalystExtractionResult,
    ledger: ProvenanceLedger,
) -> tuple[RedTeamDebate, str, bool]:
    fund_json = fundamentals.model_dump_json()
    cats_text = "\n".join(f"- [{c.category} | {c.sentiment_impact}] {c.headline} ({c.citation})" for c in catalysts.catalysts)

    system_prompt = (
        "You are an adversarial Red-Team Portfolio Risk Officer. Return STRICT JSON only. "
        "Confront the prevailing social/news narrative against exact deterministic financial numbers from quant_compute.py. "
        "Never invent financial numbers; cite ONLY metrics present in FundamentalSnapshot."
    )
    user_prompt = (
        f"Deterministic FundamentalSnapshot:\n{fund_json}\n\n"
        f"Sentiment Telemetry: Retail={telemetry.retail_sentiment:+.1f}, Specialist={telemetry.specialist_sentiment:+.1f}, "
        f"7D Velocity={telemetry.sentiment_velocity_7d:+.1f}, Flag={telemetry.divergence_flag}\n\n"
        f"Extracted Catalysts:\n{cats_text}\n\n"
        "Return exact JSON matching:\n"
        '{"bull_thesis_points": ["point 1", "point 2", "point 3"], '
        '"bear_thesis_points": ["point 1", "point 2", "point 3"], '
        '"valuation_reality_checks": ["specific cross-check citing exact P/E, margin, FCF, or growth metric", "check 2"], '
        '"narrative_vs_fundamentals_gap": "1-2 sentences contrasting crowd hype vs deterministic numbers"}'
    )
    raw_json, model_used, ai_ok = _call_structured_llm(system_prompt, user_prompt, fundamentals.ticker, "red_team_debate", ledger, prefer_fast_model=True)
    if raw_json:
        try:
            validated = RedTeamDebate.model_validate(raw_json)
            if validated.bull_thesis_points and validated.bear_thesis_points:
                return validated, model_used, ai_ok
        except Exception:
            pass

    # Deterministic quantitative reality cross-check fallback
    fpe = f"{fundamentals.forward_pe:.1f}x" if fundamentals.forward_pe is not None else "N/A"
    tpe = f"{fundamentals.trailing_pe:.1f}x" if fundamentals.trailing_pe is not None else "N/A"
    rev_g = f"{fundamentals.yoy_revenue_growth_pct:+.1f}%" if fundamentals.yoy_revenue_growth_pct is not None else "N/A"
    op_m = f"{fundamentals.operating_margin_pct:.1f}%" if fundamentals.operating_margin_pct is not None else "N/A"
    fcf_m = f"{fundamentals.fcf_margin_pct:.1f}%" if fundamentals.fcf_margin_pct is not None else "N/A"
    dte = f"{fundamentals.debt_to_equity:.2f}x" if fundamentals.debt_to_equity is not None else "N/A"
    roe = f"{fundamentals.roe_pct:.1f}%" if fundamentals.roe_pct is not None else "N/A"

    bulls = [
        f"Operating profitability benchmarked at {op_m} operating margin and {fcf_m} FCF margin supports durable internal compounding.",
        f"Top-line YoY revenue growth of {rev_g} with {roe} ROE underpins constructive specialist/institutional attention ({telemetry.specialist_sentiment:+.1f}).",
        f"Trailing 3M / 1Y price momentum ({fundamentals.return_3m_pct or 0.0:+.1f}% / {fundamentals.return_1y_pct or 0.0:+.1f}%) reflects ongoing institutional sponsorship.",
    ]
    bears = [
        f"Forward P/E of {fpe} (Trailing {tpe}) requires sustained execution with limited margin for top-line deceleration.",
        f"Social crowd positioning ({telemetry.divergence_flag}, Retail {telemetry.retail_sentiment:+.1f}) can amplify drawdowns if catalysts disappoint.",
        f"Balance-sheet Debt/Equity sits at {dte}; any macro/rate tightening or multiple compression poses valuation risk.",
    ]
    checks = [
        f"Valuation Check: Forward P/E {fpe}, EV/EBITDA {fundamentals.ev_to_ebitda or 'N/A'}, Price/Sales {fundamentals.price_to_sales or 'N/A'}.",
        f"Quality Check: YoY Rev Growth {rev_g}, Operating Margin {op_m}, FCF Margin {fcf_m}, ROE {roe}.",
    ]
    return (
        RedTeamDebate(
            bull_thesis_points=bulls,
            bear_thesis_points=bears,
            valuation_reality_checks=checks,
            narrative_vs_fundamentals_gap=(
                f"Social sentiment ({telemetry.divergence_flag}) is cross-checked against {fundamentals.ticker}'s "
                f"{fpe} Forward P/E and {op_m} operating margin."
            ),
        ),
        "deterministic-quant",
        False,
    )


def _deterministic_conviction_baseline(
    fundamentals: FundamentalSnapshot,
    telemetry: SentimentTelemetry,
) -> tuple[int, StanceLabel]:
    """Deterministic scoring anchor combining sentiment divergence and quant quality."""
    score = 50
    score += int(round(telemetry.specialist_sentiment * 0.18))
    score += int(round(telemetry.retail_sentiment * 0.06))
    if telemetry.divergence_flag == "Smart-Money Accumulation":
        score += 10
    elif telemetry.divergence_flag == "Crowded Retail Euphoria":
        score -= 8
    elif telemetry.divergence_flag == "Aligned Bullish":
        score += 5
    elif telemetry.divergence_flag == "Consensus Bearish":
        score -= 10

    if fundamentals.yoy_revenue_growth_pct is not None and fundamentals.yoy_revenue_growth_pct > 15:
        score += 6
    if fundamentals.fcf_margin_pct is not None and fundamentals.fcf_margin_pct > 15:
        score += 6
    if fundamentals.operating_margin_pct is not None and fundamentals.operating_margin_pct < 5:
        score -= 8
    if fundamentals.forward_pe is not None and fundamentals.forward_pe > 55:
        score -= 6

    score = max(0, min(100, score))
    if score >= 75:
        stance: StanceLabel = "High-Conviction Buy"
    elif score >= 60:
        stance = "Accumulate / Watchlist"
    elif score <= 38 or telemetry.divergence_flag == "Crowded Retail Euphoria":
        stance = "Crowded Risk / Avoid"
    else:
        stance = "Neutral"
    return score, stance


def _synthesize_verdict_stage(
    fundamentals: FundamentalSnapshot,
    telemetry: SentimentTelemetry,
    catalysts: CatalystExtractionResult,
    debate: RedTeamDebate,
    ledger: ProvenanceLedger,
) -> tuple[InvestmentVerdict, str, bool]:
    base_score, base_stance = _deterministic_conviction_baseline(fundamentals, telemetry)
    all_citations = [c.citation for c in catalysts.catalysts] + [
        f"{p.handle_or_outlet} ({str(p.published_at)[:10]})" for p in (telemetry.top_bullish_posts[:2] + telemetry.top_bearish_posts[:2])
    ]
    dedup_citations = list(dict.fromkeys(c for c in all_citations if c.strip()))[:8]

    system_prompt = (
        "You are Chairman of an Institutional Investment Committee. Return STRICT JSON only. "
        "Output a disciplined InvestmentVerdict grounded strictly in the provided fundamentals, catalysts, and red-team debate."
    )
    user_prompt = (
        f"Ticker: {fundamentals.ticker} ({fundamentals.company_name}) | Price: {fundamentals.current_price}\n"
        f"Fundamentals Summary: MarketCap={fundamentals.market_cap_fmt}, FwdPE={fundamentals.forward_pe}, "
        f"RevGrowth={fundamentals.yoy_revenue_growth_pct}%, OpMargin={fundamentals.operating_margin_pct}%, "
        f"FCFMargin={fundamentals.fcf_margin_pct}%, D/E={fundamentals.debt_to_equity}\n"
        f"Sentiment: Retail={telemetry.retail_sentiment:+.1f}, Specialist={telemetry.specialist_sentiment:+.1f}, "
        f"Velocity7D={telemetry.sentiment_velocity_7d:+.1f}, Divergence={telemetry.divergence_flag}\n"
        f"Debate Gap: {debate.narrative_vs_fundamentals_gap}\n"
        f"Available Citations: {json.dumps(dedup_citations)}\n\n"
        "Return exact JSON matching:\n"
        '{"conviction_score": 0-100 int, '
        '"stance": "High-Conviction Buy|Accumulate / Watchlist|Neutral|Crowded Risk / Avoid", '
        '"executive_thesis": ["bullet 1", "bullet 2", "bullet 3"], '
        '"bull_case": {"probability_pct": 0-100 int, "arguments": ["arg 1", "arg 2", "arg 3"]}, '
        '"bear_case": {"probability_pct": 0-100 int, "arguments": ["arg 1", "arg 2", "arg 3"]}, '
        '"invalidation_triggers": ["concrete price/earnings/fundamental threshold 1", "trigger 2", "trigger 3"], '
        '"citations": ["citation 1", "citation 2"]}'
    )
    raw_json, model_used, ai_ok = _call_structured_llm(
        system_prompt, user_prompt, fundamentals.ticker, "committee_verdict", ledger, prefer_fast_model=(not bool(os.getenv("NVIDIA_MODEL")))
    )
    if raw_json:
        try:
            verdict = InvestmentVerdict.model_validate(raw_json)
            if not verdict.citations:
                verdict.citations = dedup_citations
            if len(verdict.executive_thesis) >= 2 and len(verdict.invalidation_triggers) >= 2:
                return verdict, model_used, ai_ok
        except Exception:
            pass

    px_val = fundamentals.current_price or 100.0
    stop_px = round(px_val * 0.85, 2)
    bull_prob = max(20, min(80, base_score))
    bear_prob = 100 - bull_prob

    verdict = InvestmentVerdict(
        conviction_score=base_score,
        stance=base_stance,
        executive_thesis=[
            f"Dual-lens positioning flags '{telemetry.divergence_flag}' (Specialist {telemetry.specialist_sentiment:+.1f} vs. Retail {telemetry.retail_sentiment:+.1f}) across {telemetry.post_volume} tracked signals.",
            f"Fundamental cross-check confirms {fundamentals.yoy_revenue_growth_pct if fundamentals.yoy_revenue_growth_pct is not None else 'N/A'}% YoY revenue growth and {fundamentals.operating_margin_pct if fundamentals.operating_margin_pct is not None else 'N/A'}% operating margin vs. {fundamentals.forward_pe or 'N/A'}x Forward P/E.",
            f"Committee assigns {base_stance} ({base_score}/100) with explicit downside risk controls below ${stop_px:,.2f}.",
        ],
        bull_case=SideCase(probability_pct=bull_prob, arguments=debate.bull_thesis_points[:3]),
        bear_case=SideCase(probability_pct=bear_prob, arguments=debate.bear_thesis_points[:3]),
        invalidation_triggers=[
            f"Sustained weekly close below ${stop_px:,.2f} (-15% breakdown from ${px_val:,.2f} spot) invalidating trend support.",
            "Two consecutive quarters of operating or FCF margin compression (> 250 bps YoY decline).",
            "Specialist sentiment deteriorating below -20 alongside downward consensus EPS/guidance revisions.",
        ],
        citations=dedup_citations or [f"yfinance Fundamental Snapshot ({datetime.date.today().isoformat()})"],
    )
    return verdict, "deterministic-quant", False


# -----------------------------------------------------------------------------
# Main Pipeline Runner
# -----------------------------------------------------------------------------
def run_conviction_pipeline(
    ticker: str,
    custom_handles: Optional[List[str]] = None,
    force_refresh: bool = False,
    db_path=DEFAULT_DB_PATH,
    progress_callback: Optional[Callable[[str], None]] = None,
) -> ConvictionReport:
    """
    Execute the complete 4-stage Public Sentiment & Investment Conviction pipeline:
      1. Parallel free social/news ingestion + deterministic fundamental compute
      2. Dual-lens VADER+lexicon scoring & 7-day SQLite velocity tracking
      3. LLM Catalyst Extractor + Adversarial Bull/Bear Red-Team Debate
      4. Investment Committee Verdict synthesis + SQLite/Supabase snapshot persistence
    """
    sym = (ticker or "NVDA").strip().upper()
    ledger = ProvenanceLedger(run_id=f"conviction_{sym}_{datetime.date.today().isoformat()}")

    def _notify(msg: str) -> None:
        if progress_callback:
            try:
                progress_callback(msg)
            except Exception:
                pass

    _notify(f"Stage 1/4: Ingesting X, Reddit, News & computing fundamentals for {sym} in parallel...")
    with ThreadPoolExecutor(max_workers=2) as pool:
        ingest_fut = pool.submit(
            ingest_ticker_sentiment,
            sym,
            custom_handles=custom_handles,
            force_refresh=force_refresh,
            db_path=db_path,
        )
        quant_fut = pool.submit(compute_fundamental_snapshot, sym)
        bundle = ingest_fut.result()
        fundamentals = quant_fut.result()

    # Backfill price if yfinance news lacked it or vice-versa
    if fundamentals.current_price is None and bundle.current_price is not None:
        fundamentals.current_price = bundle.current_price

    _notify("Stage 2/4: Scoring Retail vs. Specialist FinTwit sentiment & 7-day velocity...")
    telemetry = score_dual_lens_sentiment(bundle, db_path=db_path)

    # Record today's snapshot & retrieve full chronological series for charts
    if telemetry.post_volume > 0 or fundamentals.current_price is not None:
        record_sentiment_snapshot(
            ticker=sym,
            price=fundamentals.current_price,
            retail_sentiment=telemetry.retail_sentiment,
            specialist_sentiment=telemetry.specialist_sentiment,
            post_volume=telemetry.post_volume,
            db_path=db_path,
        )
    history = get_sentiment_history(sym, limit=30, db_path=db_path)

    _notify("Stage 3/4: Extracting Catalysts & running Red-Team Bull vs. Bear Debate in parallel...")
    seed_cats = CatalystExtractionResult(
        catalysts=[
            CatalystItem(
                category="Earnings",
                headline=sp.text[:80],
                sentiment_impact="Bullish" if sp.sentiment_score >= 10 else ("Bearish" if sp.sentiment_score <= -10 else "Mixed"),
                citation=sp.handle_or_outlet,
                summary=sp.text[:180],
            )
            for sp in (telemetry.top_bullish_posts[:3] + telemetry.top_bearish_posts[:2])
        ],
        dominant_narrative=f"{telemetry.divergence_flag} across {telemetry.post_volume} tracked signals.",
    )
    with ThreadPoolExecutor(max_workers=2) as llm_pool:
        cat_fut = llm_pool.submit(_extract_catalysts_stage, sym, fundamentals.company_name, bundle, telemetry, ledger)
        deb_fut = llm_pool.submit(_red_team_debate_stage, fundamentals, telemetry, seed_cats, ledger)
        catalysts, cat_model, cat_ai = cat_fut.result()
        debate, deb_model, deb_ai = deb_fut.result()

    _notify("Stage 4/4: Synthesizing Committee Investment Verdict & Invalidation Triggers...")
    verdict, ver_model, ver_ai = _synthesize_verdict_stage(fundamentals, telemetry, catalysts, debate, ledger)

    ai_generated = bool(ver_ai or deb_ai or cat_ai)
    model_used = ver_model if ver_ai else (deb_model if deb_ai else (cat_model if cat_ai else "deterministic-quant"))

    report = ConvictionReport(
        ticker=sym,
        company_name=fundamentals.company_name,
        llm_model_used=model_used,
        ai_generated=ai_generated,
        cache_hit=bundle.cache_hit,
        fundamentals=fundamentals,
        sentiment=telemetry,
        catalysts=catalysts,
        debate=debate,
        verdict=verdict,
        source_statuses=bundle.source_statuses,
        warnings=bundle.warnings,
        history=history,
    )
    record_signal_from_report(report, is_demo=False, db_path=db_path)
    return report
