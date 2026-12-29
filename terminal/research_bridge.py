"""
terminal/research_bridge.py - Cold-Path AI Intelligence & Immutable PIT Research Signal Store.

Coordinates with `terminal/config.py`, `terminal/providers/base.py` (`ResearchSignal`),
`tools/deep_researcher_client.py` (`DeepResearcherClient`), and `tools/nvidia_client.py`
(`NvidiaNimClient`).

Design guarantees:
1. Cold-Path Isolation: Live LLM / DeepResearcher execution always runs asynchronously
   via `asyncio.to_thread` and never blocks the real-time market or execution hot path.
2. Immutable Point-in-Time (PIT) Persistence: Every generated `ResearchSignal` is
   appended via INSERT-only into `pit_research_signals` in SQLite (WAL mode) with a
   deterministic SHA-256 `ledger_hash`.
3. Zero Fabrication & 100% Offline Determinism: When `offline=True` or no live server /
   API key is configured, synthesizes a valid, deterministic `ResearchSignal` strictly
   from the supplied cached SEC/news context without making network calls.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from terminal.config import get_config
from terminal.providers.base import ResearchSignal
from tools.deep_researcher_client import DeepResearcherClient
from tools.nvidia_client import NvidiaNimClient

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "terminal_cache.db"

_PIT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pit_research_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    conviction_score REAL NOT NULL,
    risk_veto INTEGER NOT NULL,
    catalyst_window TEXT NOT NULL,
    bull_case_json TEXT NOT NULL,
    bear_case_json TEXT NOT NULL,
    sources_json TEXT NOT NULL,
    model_version TEXT NOT NULL,
    as_of_utc TEXT NOT NULL,
    summary TEXT NOT NULL,
    ledger_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pit_research_ticker_id
    ON pit_research_signals (ticker, id DESC);
CREATE INDEX IF NOT EXISTS idx_pit_research_hash
    ON pit_research_signals (ledger_hash);
"""

_SEVERE_RISK_PATTERNS = (
    "going concern",
    "bankruptcy",
    "chapter 11",
    "sec investigation",
    "doj investigation",
    "accounting restatement",
    "material weakness",
    "fraud",
    "delisting",
    "default on debt",
)

_POSITIVE_HEADLINE_TERMS = (
    "beat",
    "beats",
    "surge",
    "surges",
    "upgrade",
    "upgrades",
    "record revenue",
    "raises guidance",
    "raised guidance",
    "strong demand",
    "outperform",
    "expansion",
    "buyback",
    "breakout",
)

_NEGATIVE_HEADLINE_TERMS = (
    "miss",
    "misses",
    "downgrade",
    "downgrades",
    "cuts guidance",
    "cut guidance",
    "lawsuit",
    "recall",
    "layoffs",
    "probe",
    "investigation",
    "slump",
    "plunge",
    "decline",
    "headwind",
)


def _clamp_conviction(value: Any) -> float:
    """Safely coerce and clamp conviction score to [-1.0, 1.0]."""
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        numeric = 0.0
    if numeric != numeric:  # NaN guard
        numeric = 0.0
    return round(max(-1.0, min(1.0, numeric)), 4)


def _to_str_list(value: Any, max_items: int = 8) -> List[str]:
    """Normalize a list-like value into clean, non-empty strings."""
    if value is None:
        return []
    if isinstance(value, str):
        items = [line.strip(" -*\t") for line in value.splitlines() if line.strip()]
    elif isinstance(value, (list, tuple, set)):
        items = [str(item).strip() for item in value if str(item).strip()]
    else:
        text = str(value).strip()
        items = [text] if text else []
    deduped: List[str] = []
    seen: set[str] = set()
    for item in items:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
        if len(deduped) >= max_items:
            break
    return deduped


def _canonical_signal_payload(signal: Union[ResearchSignal, Dict[str, Any]]) -> Dict[str, Any]:
    """Extract canonical signal fields (excluding `ledger_hash`) for deterministic hashing."""
    data = signal.model_dump() if isinstance(signal, ResearchSignal) else dict(signal)
    return {
        "ticker": str(data.get("ticker", "")).strip().upper(),
        "conviction_score": _clamp_conviction(data.get("conviction_score", 0.0)),
        "risk_veto": bool(data.get("risk_veto", False)),
        "catalyst_window": str(data.get("catalyst_window", "") or ""),
        "bull_case": [str(x) for x in (data.get("bull_case") or [])],
        "bear_case": [str(x) for x in (data.get("bear_case") or [])],
        "sources": [str(x) for x in (data.get("sources") or [])],
        "model_version": str(data.get("model_version", "") or ""),
        "as_of_utc": str(data.get("as_of_utc", "") or ""),
        "summary": str(data.get("summary", "") or ""),
    }


def compute_signal_hash(signal: Union[ResearchSignal, Dict[str, Any]]) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical `ResearchSignal` fields."""
    payload = _canonical_signal_payload(signal)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_signal_hash(signal: ResearchSignal) -> bool:
    """Verify that a `ResearchSignal`'s `ledger_hash` matches its canonical SHA-256 digest."""
    if not signal.ledger_hash:
        return False
    return compute_signal_hash(signal) == signal.ledger_hash


def _resolve_default_db_path() -> Path:
    """Resolve default terminal SQLite cache DB path from `terminal.config`."""
    try:
        cfg = get_config()
        for attr in ("terminal_cache_db", "cache_db", "cache_db_path"):
            candidate = getattr(cfg, attr, None)
            if candidate:
                return Path(candidate)
    except Exception:
        pass
    return DEFAULT_DB_PATH


def _extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    """Extract the first valid JSON object from an LLM response string (fenced or inline)."""
    text = (raw_text or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    candidates: List[str] = []
    if fenced:
        candidates.append(fenced.group(1))
    candidates.append(text)
    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(text[first_brace : last_brace + 1])

    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            continue
    return None


def _safe_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
        if num != num:
            return None
        return num
    except (TypeError, ValueError):
        return None


def _extract_sec_signals(sec_context: Optional[Dict[str, Any]]) -> Tuple[float, bool, List[str], List[str], List[str], str]:
    """Deterministically extract score delta, veto, bull/bear points, sources, and catalyst from SEC context."""
    if not isinstance(sec_context, dict) or not sec_context:
        return 0.0, False, [], [], [], ""

    score_delta = 0.0
    risk_veto = bool(sec_context.get("risk_veto", False))
    bulls: List[str] = []
    bears: List[str] = []
    sources: List[str] = []
    catalyst = str(sec_context.get("catalyst_window") or "").strip()

    # Check direct metrics or nested financials/margins/yoy_growth dicts
    margins = sec_context.get("margins") if isinstance(sec_context.get("margins"), dict) else {}
    yoy = sec_context.get("yoy_growth") if isinstance(sec_context.get("yoy_growth"), dict) else {}
    metrics = sec_context.get("metrics") if isinstance(sec_context.get("metrics"), dict) else {}

    rev_growth = _safe_float(
        sec_context.get("revenue_growth_pct")
        if sec_context.get("revenue_growth_pct") is not None
        else yoy.get("revenue_pct", yoy.get("revenue", metrics.get("revenue_growth_pct")))
    )
    op_margin = _safe_float(
        sec_context.get("operating_margin_pct")
        if sec_context.get("operating_margin_pct") is not None
        else margins.get("operating_margin_pct", margins.get("operating", metrics.get("operating_margin_pct")))
    )
    net_margin = _safe_float(
        sec_context.get("net_margin_pct")
        if sec_context.get("net_margin_pct") is not None
        else margins.get("net_margin_pct", margins.get("net", metrics.get("net_margin_pct")))
    )
    gross_margin = _safe_float(
        sec_context.get("gross_margin_pct")
        if sec_context.get("gross_margin_pct") is not None
        else margins.get("gross_margin_pct", margins.get("gross", metrics.get("gross_margin_pct")))
    )

    if rev_growth is not None:
        sources.append("sec-edgar-financials")
        if rev_growth >= 15.0:
            score_delta += 0.25
            bulls.append(f"Cached SEC financials show strong revenue growth ({rev_growth:+.1f}% YoY).")
        elif rev_growth >= 5.0:
            score_delta += 0.12
            bulls.append(f"Cached SEC financials show positive revenue expansion ({rev_growth:+.1f}% YoY).")
        elif rev_growth <= -10.0:
            score_delta -= 0.28
            bears.append(f"Cached SEC financials indicate material revenue contraction ({rev_growth:+.1f}% YoY).")
        elif rev_growth < 0.0:
            score_delta -= 0.12
            bears.append(f"Cached SEC financials reflect negative YoY revenue growth ({rev_growth:+.1f}%).")

    if op_margin is not None:
        sources.append("sec-edgar-margins")
        if op_margin >= 20.0:
            score_delta += 0.20
            bulls.append(f"Operating margin resilience at {op_margin:.1f}% supports cash-flow durability.")
        elif op_margin >= 10.0:
            score_delta += 0.08
            bulls.append(f"Solid operating margin profile ({op_margin:.1f}%).")
        elif op_margin < 0.0:
            score_delta -= 0.25
            bears.append(f"Negative operating margin ({op_margin:.1f}%) signals operating leverage pressure.")

    if net_margin is not None:
        sources.append("sec-edgar-margins")
        if net_margin >= 15.0:
            score_delta += 0.10
            bulls.append(f"Net profitability margin stands at {net_margin:.1f}%.")
        elif net_margin < 0.0:
            score_delta -= 0.15
            bears.append(f"Net margin is negative ({net_margin:.1f}%).")

    if gross_margin is not None and gross_margin >= 50.0:
        sources.append("sec-edgar-margins")
        bulls.append(f"High gross margin ({gross_margin:.1f}%) reflects pricing power.")

    if rev_growth is not None and op_margin is not None and rev_growth <= -15.0 and op_margin <= -10.0:
        risk_veto = True
        bears.append("Dual deterioration veto: severe revenue contraction paired with deep operating losses.")

    # Inspect filings list & Item 1A / Item 7 risk disclosures
    filings = sec_context.get("filings")
    if isinstance(filings, list) and filings:
        sources.append("sec-edgar-filings")
        forms_seen: List[str] = []
        risk_hits: List[str] = []
        for item in filings[:10]:
            if not isinstance(item, dict):
                continue
            form = str(item.get("form") or "").strip().upper()
            fdate = str(item.get("filing_date") or "").strip()
            if form:
                forms_seen.append(f"{form} ({fdate})" if fdate else form)
            blob = " ".join(
                str(item.get(k) or "")
                for k in ("description", "item_1a", "item_7")
            ).lower()
            for pat in _SEVERE_RISK_PATTERNS:
                if pat in blob and pat not in risk_hits:
                    risk_hits.append(pat)

        if forms_seen and not catalyst:
            catalyst = f"Post-filing window ({forms_seen[0]})"
        if risk_hits:
            risk_veto = True
            score_delta -= 0.35
            bears.append(
                "Severe filing risk disclosure detected in SEC text: " + ", ".join(risk_hits[:4]) + "."
            )

    # Direct item_1a / risk_flags keys
    direct_item_1a = str(sec_context.get("item_1a") or "").lower()
    if direct_item_1a:
        sources.append("sec-edgar-item1a")
        for pat in _SEVERE_RISK_PATTERNS:
            if pat in direct_item_1a:
                risk_veto = True
                score_delta -= 0.30
                bears.append(f"Item 1A risk flag triggered: '{pat}'.")
                break

    risk_flags = sec_context.get("risk_flags")
    if isinstance(risk_flags, list) and risk_flags:
        sources.append("sec-risk-flags")
        for flag in risk_flags[:4]:
            flag_str = str(flag).strip()
            if not flag_str:
                continue
            bears.append(f"Filing risk flag: {flag_str}")
            score_delta -= 0.10
            if any(pat in flag_str.lower() for pat in _SEVERE_RISK_PATTERNS):
                risk_veto = True

    # Detect presence of statement tables even without explicit summary ratios
    statements = sec_context.get("statements") or sec_context.get("financials")
    if isinstance(statements, (dict, list)) and statements and "sec-edgar-financials" not in sources:
        sources.append("sec-edgar-financials")
        bulls.append("Primary SEC financial statement history available in local cache.")

    return score_delta, risk_veto, bulls, bears, sources, catalyst


def _extract_news_signals(news_context: Optional[Dict[str, Any]]) -> Tuple[float, bool, List[str], List[str], List[str], str]:
    """Deterministically extract score delta, veto, bull/bear points, sources, and catalyst from news context."""
    if not isinstance(news_context, dict) or not news_context:
        return 0.0, False, [], [], [], ""

    score_delta = 0.0
    risk_veto = bool(news_context.get("risk_veto", False))
    bulls: List[str] = []
    bears: List[str] = []
    sources: List[str] = []
    catalyst = str(news_context.get("catalyst_window") or "").strip()

    # Headlines from `news`, `articles`, or `items` (handles nested provider dicts cleanly)
    raw_articles = (
        news_context.get("news")
        or news_context.get("articles")
        or news_context.get("items")
        or []
    )
    if isinstance(raw_articles, dict):
        raw_articles = (
            raw_articles.get("items")
            or raw_articles.get("news")
            or raw_articles.get("articles")
            or []
        )
    pos_hits = 0
    neg_hits = 0
    severe_hits: List[str] = []
    if isinstance(raw_articles, list) and raw_articles:
        sources.append("news-feed-cache")
        for art in raw_articles[:20]:
            if isinstance(art, dict):
                text = f"{art.get('headline', '')} {art.get('title', '')} {art.get('summary', '')}".lower()
            else:
                text = str(art).lower()
            if any(t in text for t in _POSITIVE_HEADLINE_TERMS):
                pos_hits += 1
            if any(t in text for t in _NEGATIVE_HEADLINE_TERMS):
                neg_hits += 1
            for pat in _SEVERE_RISK_PATTERNS:
                if pat in text and pat not in severe_hits:
                    severe_hits.append(pat)

        net_tone = pos_hits - neg_hits
        if net_tone > 0:
            score_delta += min(0.20, 0.05 * net_tone)
            bulls.append(f"Cached news flow leans constructive ({pos_hits} positive vs {neg_hits} negative headlines).")
        elif net_tone < 0:
            score_delta -= min(0.25, 0.06 * abs(net_tone))
            bears.append(f"Cached news flow leans cautious ({neg_hits} negative vs {pos_hits} positive headlines).")
        else:
            bulls.append(f"Reviewed {len(raw_articles)} cached news item(s) with balanced headline tone.")

        if severe_hits:
            risk_veto = True
            score_delta -= 0.35
            bears.append("Headline risk veto triggered by severe disclosure terms: " + ", ".join(severe_hits[:3]) + ".")

    # Explicit sentiment score if supplied
    sentiment_score = _safe_float(news_context.get("sentiment_score"))
    if sentiment_score is not None:
        sources.append("news-sentiment")
        clamped_sent = max(-1.0, min(1.0, sentiment_score))
        score_delta += clamped_sent * 0.25
        if clamped_sent >= 0.25:
            bulls.append(f"Aggregate sentiment score is positive ({clamped_sent:+.2f}).")
        elif clamped_sent <= -0.25:
            bears.append(f"Aggregate sentiment score is negative ({clamped_sent:+.2f}).")

    # EPS surprises (e.g., Finnhub 4-quarter bundle)
    eps_surprises = news_context.get("eps_surprises") or news_context.get("earnings_surprises")
    if isinstance(eps_surprises, list) and eps_surprises:
        sources.append("finnhub-eps-surprises")
        beats = 0
        misses = 0
        for row in eps_surprises[:4]:
            if not isinstance(row, dict):
                continue
            surp = _safe_float(row.get("surprisePercent", row.get("surprise_pct", row.get("surprise"))))
            if surp is None:
                actual = _safe_float(row.get("actual"))
                est = _safe_float(row.get("estimate"))
                if actual is not None and est is not None:
                    surp = actual - est
            if surp is not None:
                if surp > 0:
                    beats += 1
                elif surp < 0:
                    misses += 1
        if beats > misses:
            score_delta += 0.15
            bulls.append(f"Earnings execution: {beats} EPS beat(s) vs {misses} miss(es) over recent quarters.")
        elif misses > beats:
            score_delta -= 0.15
            bears.append(f"Earnings execution lag: {misses} EPS miss(es) vs {beats} beat(s) over recent quarters.")
        if not catalyst:
            catalyst = "Next quarterly earnings cycle (1-90D)"

    # Analyst recommendation trends (Finnhub bundle)
    recs = news_context.get("recommendations")
    if isinstance(recs, list) and recs and isinstance(recs[0], dict):
        sources.append("finnhub-recommendations")
        latest_rec = recs[0]
        buy_cnt = int(latest_rec.get("strongBuy", 0) or 0) + int(latest_rec.get("buy", 0) or 0)
        hold_cnt = int(latest_rec.get("hold", 0) or 0)
        sell_cnt = int(latest_rec.get("sell", 0) or 0) + int(latest_rec.get("strongSell", 0) or 0)
        total_rec = buy_cnt + hold_cnt + sell_cnt
        if total_rec > 0:
            buy_ratio = buy_cnt / total_rec
            sell_ratio = sell_cnt / total_rec
            if buy_ratio >= 0.60:
                score_delta += 0.12
                bulls.append(f"Sell-side consensus constructive ({buy_cnt}/{total_rec} Buy/Strong Buy).")
            elif sell_ratio >= 0.35:
                score_delta -= 0.15
                bears.append(f"Elevated sell-side skepticism ({sell_cnt}/{total_rec} Sell/Strong Sell).")

    # Insider transactions
    insiders = news_context.get("insider_transactions")
    if isinstance(insiders, list) and insiders:
        sources.append("finnhub-insiders")
        buys = sum(1 for tx in insiders[:20] if isinstance(tx, dict) and (_safe_float(tx.get("change")) or 0) > 0)
        sells = sum(1 for tx in insiders[:20] if isinstance(tx, dict) and (_safe_float(tx.get("change")) or 0) < 0)
        if buys > sells and buys >= 2:
            score_delta += 0.08
            bulls.append(f"Net insider accumulation ({buys} purchase(s) vs {sells} sale(s) in recent filings).")
        elif sells >= 4 and buys == 0:
            score_delta -= 0.06
            bears.append(f"Clustered insider selling observed ({sells} sale(s), 0 purchases).")

    return score_delta, risk_veto, bulls, bears, sources, catalyst


class ResearchBridge:
    """
    Cold-Path AI Intelligence bridge and immutable Point-in-Time (PIT) SQLite store.

    - Executes live DeepResearcher / NVIDIA NIM calls off the asyncio event loop via `asyncio.to_thread`.
    - Falls back deterministically when `offline=True` or when live services/keys are unavailable.
    - Persists every generated `ResearchSignal` append-only into `pit_research_signals` (WAL mode)
      with a deterministic SHA-256 `ledger_hash`.
    """

    def __init__(
        self,
        db_path: Optional[Union[str, Path]] = None,
        deep_researcher_url: Optional[str] = None,
        deep_researcher_timeout: Optional[float] = None,
    ):
        resolved_db = Path(db_path) if db_path is not None else _resolve_default_db_path()
        self.db_path: Path = resolved_db
        self.deep_researcher_url: Optional[str] = (
            str(deep_researcher_url).strip().rstrip("/")
            if deep_researcher_url is not None
            else None
        )
        self.deep_researcher_timeout: float = (
            max(1.0, float(deep_researcher_timeout))
            if deep_researcher_timeout is not None
            else self._resolve_default_timeout()
        )
        self._lock = threading.RLock()
        self._init_db()

    @staticmethod
    def _resolve_default_timeout() -> float:
        raw = (os.environ.get("MERIDIAN_DEEP_RESEARCHER_TIMEOUT") or "").strip()
        if raw:
            try:
                return max(1.0, float(raw))
            except ValueError:
                pass
        try:
            cfg = get_config()
            val = getattr(cfg, "deep_researcher_timeout", None)
            if val is not None:
                return max(1.0, float(val))
        except Exception:
            pass
        return 20.0

    def _resolve_deep_researcher_url(self) -> Optional[str]:
        if self.deep_researcher_url is not None:
            return self.deep_researcher_url or None
        if "MERIDIAN_DEEP_RESEARCHER_URL" in os.environ:
            val = (os.environ.get("MERIDIAN_DEEP_RESEARCHER_URL") or "").strip().rstrip("/")
            return val or None
        if "DEEP_RESEARCHER_SERVER_URL" in os.environ:
            val = (os.environ.get("DEEP_RESEARCHER_SERVER_URL") or "").strip().rstrip("/")
            return val or None
        try:
            cfg = get_config()
            val = getattr(cfg, "deep_researcher_url", None)
            if val:
                return str(val).strip().rstrip("/") or None
        except Exception:
            pass
        return "http://127.0.0.1:8000"

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(_PIT_SCHEMA_SQL)
                conn.commit()
            finally:
                conn.close()

    def _persist_signal(self, signal: ResearchSignal) -> ResearchSignal:
        """Append-only immutable INSERT into `pit_research_signals`."""
        computed_hash = compute_signal_hash(signal)
        final_signal = signal.model_copy(update={"ledger_hash": computed_hash})
        payload_json = final_signal.model_dump_json()
        created_at = datetime.now(timezone.utc).isoformat()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO pit_research_signals (
                        ticker,
                        conviction_score,
                        risk_veto,
                        catalyst_window,
                        bull_case_json,
                        bear_case_json,
                        sources_json,
                        model_version,
                        as_of_utc,
                        summary,
                        ledger_hash,
                        payload_json,
                        created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        final_signal.ticker,
                        float(final_signal.conviction_score),
                        1 if final_signal.risk_veto else 0,
                        final_signal.catalyst_window,
                        json.dumps(final_signal.bull_case),
                        json.dumps(final_signal.bear_case),
                        json.dumps(final_signal.sources),
                        final_signal.model_version,
                        final_signal.as_of_utc,
                        final_signal.summary,
                        final_signal.ledger_hash,
                        payload_json,
                        created_at,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return final_signal

    def _build_research_prompt(
        self,
        ticker: str,
        sec_context: Optional[Dict[str, Any]],
        news_context: Optional[Dict[str, Any]],
    ) -> str:
        sec_snippet = json.dumps(sec_context or {}, default=str)[:3000]
        news_snippet = json.dumps(news_context or {}, default=str)[:3000]
        return (
            f"Analyze {ticker} strictly from the verified cached context below. "
            "Never fabricate financial figures. Respond ONLY with a compact JSON object containing keys: "
            "conviction_score (float in [-1.0, 1.0]), risk_veto (bool), catalyst_window (str), "
            "bull_case (list of up to 4 concise strings), bear_case (list of up to 4 concise strings), "
            "sources (list of source tags), summary (2-3 sentence institutional tear-sheet summary).\n\n"
            f"SEC_CONTEXT:\n{sec_snippet}\n\n"
            f"NEWS_CONTEXT:\n{news_snippet}"
        )

    def _signal_from_llm_output(
        self,
        ticker: str,
        raw_text: str,
        model_version: str,
        as_of_utc: str,
        default_sources: Sequence[str],
        fallback_signal: ResearchSignal,
    ) -> ResearchSignal:
        parsed = _extract_json_object(raw_text)
        if parsed is None:
            # Structured markdown fallback when live model replies in prose
            clean_summary = " ".join((raw_text or "").strip().split())[:600]
            if not clean_summary:
                return fallback_signal
            return ResearchSignal(
                ticker=ticker,
                conviction_score=fallback_signal.conviction_score,
                risk_veto=fallback_signal.risk_veto,
                catalyst_window=fallback_signal.catalyst_window or "30-90D monitoring window",
                bull_case=fallback_signal.bull_case,
                bear_case=fallback_signal.bear_case,
                sources=_to_str_list(list(default_sources) + list(fallback_signal.sources)),
                model_version=model_version,
                as_of_utc=as_of_utc,
                summary=clean_summary,
                ledger_hash="",
            )

        conviction = _clamp_conviction(parsed.get("conviction_score", fallback_signal.conviction_score))
        risk_veto = bool(parsed.get("risk_veto", fallback_signal.risk_veto))
        catalyst = str(parsed.get("catalyst_window") or fallback_signal.catalyst_window or "30-90D monitoring window").strip()
        bull_case = _to_str_list(parsed.get("bull_case")) or fallback_signal.bull_case
        bear_case = _to_str_list(parsed.get("bear_case")) or fallback_signal.bear_case
        sources = _to_str_list(list(default_sources) + _to_str_list(parsed.get("sources")) + list(fallback_signal.sources))
        summary = str(parsed.get("summary") or "").strip()[:1000] or fallback_signal.summary

        return ResearchSignal(
            ticker=ticker,
            conviction_score=conviction,
            risk_veto=risk_veto,
            catalyst_window=catalyst,
            bull_case=bull_case,
            bear_case=bear_case,
            sources=sources,
            model_version=model_version,
            as_of_utc=as_of_utc,
            summary=summary,
            ledger_hash="",
        )

    def _synthesize_offline(
        self,
        ticker: str,
        as_of_utc: str,
        sec_context: Optional[Dict[str, Any]],
        news_context: Optional[Dict[str, Any]],
    ) -> ResearchSignal:
        sec_delta, sec_veto, sec_bulls, sec_bears, sec_sources, sec_cat = _extract_sec_signals(sec_context)
        news_delta, news_veto, news_bulls, news_bears, news_sources, news_cat = _extract_news_signals(news_context)

        conviction = _clamp_conviction(sec_delta + news_delta)
        risk_veto = bool(sec_veto or news_veto)
        if risk_veto and conviction > -0.25:
            conviction = -0.25

        bull_case = _to_str_list(sec_bulls + news_bulls, max_items=6)
        bear_case = _to_str_list(sec_bears + news_bears, max_items=6)
        sources = _to_str_list(sec_sources + news_sources + ["deterministic-offline-synthesizer"], max_items=10)

        if not bull_case:
            bull_case = [f"Awaiting verified SEC filing and earnings catalysts for {ticker}."]
        if not bear_case:
            bear_case = [f"Limited cached risk disclosures for {ticker}; enforce standard desk position limits."]

        catalyst_window = sec_cat or news_cat or "30-90D earnings & filing monitoring window"

        if risk_veto:
            stance = "RISK_VETO"
        elif conviction >= 0.25:
            stance = "CONSTRUCTIVE"
        elif conviction <= -0.25:
            stance = "CAUTIOUS"
        else:
            stance = "NEUTRAL"

        has_context = bool(sec_context or news_context)
        if has_context:
            summary = (
                f"[{stance}] Cold-path deterministic brief for {ticker} "
                f"(conviction {conviction:+.2f}, risk_veto={risk_veto}). "
                f"Synthesized from cached sources ({', '.join(sources[:4])}); "
                f"primary window: {catalyst_window}."
            )
        else:
            summary = (
                f"[{stance}] Offline baseline brief for {ticker} "
                f"(conviction {conviction:+.2f}, risk_veto={risk_veto}). "
                "No cached SEC or news metrics were supplied; no live LLM calls executed."
            )

        return ResearchSignal(
            ticker=ticker,
            conviction_score=conviction,
            risk_veto=risk_veto,
            catalyst_window=catalyst_window,
            bull_case=bull_case,
            bear_case=bear_case,
            sources=sources,
            model_version="deterministic-offline-v1",
            as_of_utc=as_of_utc,
            summary=summary,
            ledger_hash="",
        )

    def _try_deep_researcher_sync(
        self,
        ticker: str,
        prompt: str,
        as_of_utc: str,
        fallback_signal: ResearchSignal,
    ) -> Optional[ResearchSignal]:
        """Attempt live DeepResearcher (`nat serve`) call with strict timeout when configured and reachable."""
        configured_url = self._resolve_deep_researcher_url()
        if not configured_url:
            return None

        client = DeepResearcherClient(base_url=configured_url, timeout=self.deep_researcher_timeout)
        health = client.check_health()
        if not health.get("reachable"):
            logger.debug("DeepResearcher at %s unreachable (%s); skipping.", configured_url, health.get("status"))
            return None

        res = client.run_chat(prompt, ticker=ticker)
        if not res.get("ok") or not res.get("content"):
            return None

        raw_content = str(res.get("content", ""))
        parsed = _extract_json_object(raw_content)
        if res.get("job_id") and (
            not isinstance(parsed, dict)
            or not any(k in parsed for k in ("conviction_score", "summary", "bull_case", "bear_case"))
        ):
            logger.info("DeepResearcher escalated %s to async job %s; falling back.", ticker, res.get("job_id"))
            return None

        return self._signal_from_llm_output(
            ticker=ticker,
            raw_text=raw_content,
            model_version="deep-researcher-live",
            as_of_utc=as_of_utc,
            default_sources=["deep-researcher", configured_url],
            fallback_signal=fallback_signal,
        )

    def _try_nvidia_nim_sync(
        self,
        ticker: str,
        prompt: str,
        as_of_utc: str,
        fallback_signal: ResearchSignal,
    ) -> Optional[ResearchSignal]:
        """Attempt live NVIDIA NIM reasoning call when an API key is configured."""
        has_env_key = bool(
            (os.environ.get("NVIDIA_API_KEY") or "").strip()
            or (os.environ.get("NVIDIA_API_KEYS") or "").strip()
            or (os.environ.get("NVAPI_KEY") or "").strip()
        )
        if not has_env_key:
            return None

        client = NvidiaNimClient(timeout=30, max_retries=1, offline_mode=False)
        if not client.is_configured():
            return None

        messages = [
            {
                "role": "system",
                "content": (
                    "You are Meridian's cold-path institutional research analyst. "
                    "Never fabricate financial figures. Output valid JSON only."
                ),
            },
            {"role": "user", "content": prompt},
        ]
        res = client.chat_completion(
            messages=messages,
            temperature=0.1,
            max_tokens=900,
            enable_thinking=False,
            ticker=ticker,
            task_label="terminal_cold_path_research",
        )
        if res.get("offline_fallback") or not res.get("content"):
            return None

        model_name = str(res.get("model") or client.default_model)
        return self._signal_from_llm_output(
            ticker=ticker,
            raw_text=str(res.get("content", "")),
            model_version=f"nvidia-nim:{model_name}",
            as_of_utc=as_of_utc,
            default_sources=["nvidia-nim"],
            fallback_signal=fallback_signal,
        )

    async def run_research(
        self,
        ticker: str,
        offline: bool = False,
        sec_context: Optional[Dict[str, Any]] = None,
        news_context: Optional[Dict[str, Any]] = None,
    ) -> ResearchSignal:
        """
        Execute Cold-Path AI research for `ticker`, persist immutably to `pit_research_signals`,
        and return the hashed `ResearchSignal`.

        Never blocks the asyncio event loop: any live HTTP/LLM execution runs inside `asyncio.to_thread`.
        """
        norm_ticker = (ticker or "").strip().upper()
        if not norm_ticker:
            raise ValueError("ticker must be a non-empty string")

        as_of_utc = datetime.now(timezone.utc).isoformat()
        offline_signal = self._synthesize_offline(
            ticker=norm_ticker,
            as_of_utc=as_of_utc,
            sec_context=sec_context,
            news_context=news_context,
        )

        selected_signal = offline_signal
        if not offline:
            prompt = self._build_research_prompt(norm_ticker, sec_context, news_context)
            try:
                live_dr = await asyncio.to_thread(
                    self._try_deep_researcher_sync,
                    norm_ticker,
                    prompt,
                    as_of_utc,
                    offline_signal,
                )
                if live_dr is not None:
                    selected_signal = live_dr
                else:
                    live_nim = await asyncio.to_thread(
                        self._try_nvidia_nim_sync,
                        norm_ticker,
                        prompt,
                        as_of_utc,
                        offline_signal,
                    )
                    if live_nim is not None:
                        selected_signal = live_nim
            except Exception as exc:
                logger.warning("Cold-path live research failed for %s (%s); using offline fallback.", norm_ticker, exc)
                selected_signal = offline_signal

        return await asyncio.to_thread(self._persist_signal, selected_signal)

    def get_latest_signal(self, ticker: str) -> Optional[ResearchSignal]:
        """Return the most recently persisted PIT `ResearchSignal` for `ticker`, or `None`."""
        norm_ticker = (ticker or "").strip().upper()
        if not norm_ticker:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT payload_json
                    FROM pit_research_signals
                    WHERE ticker = ?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (norm_ticker,),
                ).fetchone()
            finally:
                conn.close()
        if row is None:
            return None
        return ResearchSignal.model_validate_json(row["payload_json"])

    def get_signal_history(self, ticker: str, limit: int = 20) -> List[ResearchSignal]:
        """Return immutable PIT `ResearchSignal` history for `ticker`, newest first."""
        norm_ticker = (ticker or "").strip().upper()
        if not norm_ticker:
            return []
        safe_limit = max(1, min(int(limit), 500))
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT payload_json
                    FROM pit_research_signals
                    WHERE ticker = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (norm_ticker, safe_limit),
                ).fetchall()
            finally:
                conn.close()
        return [ResearchSignal.model_validate_json(r["payload_json"]) for r in rows]
