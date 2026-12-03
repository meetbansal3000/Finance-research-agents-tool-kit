"""
agents/watchlist_screener.py - Rate-Limit-Safe Batch Watchlist Screener & Divergence Ranker
Orchestrates 2 to 10 tickers cleanly across:
  - 6-hour SQLite report & ingestion cache (`data/sentiment_cache.db`)
  - Bounded concurrent execution (`ThreadPoolExecutor(max_workers=3)`) for fundamentals, Reddit, News & LLM
  - Strictly serialized X (`twifork`) throttling (1 ticker at a time, 1.5-2.5s jittered delay, 35-tweet cap)
  - Mid-batch X circuit breaker on HTTP 429/403 so remaining tickers complete cleanly on always-on feeds
  - Deterministic Pydantic v2 `WatchlistRow` divergence & composite alpha scoring.
"""

from __future__ import annotations

import datetime
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Dict, List, Literal, Optional, Sequence

from pydantic import BaseModel, Field

from agents.conviction_pipeline import (
    ConvictionReport,
    _extract_catalysts_stage,
    _red_team_debate_stage,
    _synthesize_verdict_stage,
    score_dual_lens_sentiment,
)
from data.quant_compute import compute_fundamental_snapshot
from data.sentiment_ingest import (
    DEFAULT_DB_PATH,
    _get_secret,
    get_cached_report_json,
    get_sentiment_history,
    ingest_ticker_sentiment,
    record_sentiment_snapshot,
    save_cached_report_json,
)
from data.signal_ledger import record_signal_from_report
from tools.ledger import ProvenanceLedger


WATCHLIST_PRESETS: Dict[str, List[str]] = {
    "AI & Semis": ["NVDA", "AMD", "AVGO", "MU", "TSM", "ARM"],
    "Mag 7": ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA"],
    "High-Beta Growth": ["PLTR", "APP", "SNOW", "CRWD", "HOOD", "COIN"],
    "Custom": [],
}

MIN_TICKERS = 2
MAX_TICKERS = 10

DivergenceRegime = Literal[
    "Smart-Money Accumulation",
    "Crowded Retail Euphoria",
    "Aligned Bullish",
    "Aligned Bearish",
    "Neutral / Mixed",
]


class WatchlistRow(BaseModel):
    """Validated screener row combining conviction, dual-lens divergence, and deterministic quant metrics."""

    ticker: str
    company_name: str
    stance: str = "Neutral"
    conviction_score: int = Field(default=0, ge=0, le=100)
    specialist_sentiment: float = Field(default=0.0, ge=-100.0, le=100.0)
    retail_sentiment: float = Field(default=0.0, ge=-100.0, le=100.0)
    divergence_spread: float = Field(default=0.0, ge=-200.0, le=200.0)
    sentiment_velocity_7d: float = 0.0
    divergence_regime: DivergenceRegime = "Neutral / Mixed"
    alpha_rank_score: float = 0.0
    current_price: Optional[float] = None
    forward_pe: Optional[float] = None
    return_1m_pct: Optional[float] = None
    post_volume: int = 0
    cache_hit: bool = False
    status: Literal["OK", "ERROR"] = "OK"
    error_message: Optional[str] = None
    report_json: Optional[str] = None


class WatchlistBatchResult(BaseModel):
    """Complete batch output returned by run_watchlist_screener."""

    preset_name: str = "Custom"
    tickers_requested: List[str] = Field(default_factory=list)
    rows: List[WatchlistRow] = Field(default_factory=list)
    x_circuit_breaker_tripped: bool = False
    warnings: List[str] = Field(default_factory=list)
    elapsed_seconds: float = 0.0
    generated_at: str = Field(
        default_factory=lambda: datetime.datetime.now(datetime.timezone.utc).isoformat()
    )


def parse_and_validate_tickers(tickers_input: Sequence[str] | str) -> tuple[List[str], Optional[str]]:
    """
    Parse and deduplicate 2..10 ticker symbols.
    Raises ValueError if fewer than 2 valid symbols remain; truncates cleanly at 10 with a warning.
    """
    if isinstance(tickers_input, str):
        raw_items = [t.strip().upper() for t in tickers_input.replace("\n", ",").split(",")]
    else:
        raw_items = [str(t or "").strip().upper() for t in tickers_input]

    cleaned: List[str] = []
    for sym in raw_items:
        sym = sym.lstrip("$").strip()
        if sym and sym not in cleaned:
            cleaned.append(sym)

    if len(cleaned) < MIN_TICKERS:
        raise ValueError(f"Please provide between {MIN_TICKERS} and {MAX_TICKERS} unique tickers (received {len(cleaned)}).")

    trunc_warning: Optional[str] = None
    if len(cleaned) > MAX_TICKERS:
        trunc_warning = f"Hard-capped watchlist at {MAX_TICKERS} tickers (truncated {', '.join(cleaned[MAX_TICKERS:])}) to protect free-tier rate limits & RAM."
        cleaned = cleaned[:MAX_TICKERS]

    return cleaned, trunc_warning


def classify_divergence_regime(
    specialist_sentiment: float,
    retail_sentiment: float,
) -> tuple[float, DivergenceRegime]:
    """
    Deterministically compute divergence spread (specialist - retail, in [-200, +200])
    and assign the exact divergence regime:
      - Smart-Money Accumulation: spread >= +25 and specialist > 10
      - Crowded Retail Euphoria: spread <= -25 and retail > 20
      - Aligned Bullish: both > +15
      - Aligned Bearish: both < -15
      - Neutral / Mixed: all other cases
    """
    spec = max(-100.0, min(100.0, float(specialist_sentiment)))
    ret = max(-100.0, min(100.0, float(retail_sentiment)))
    spread = round(max(-200.0, min(200.0, spec - ret)), 2)

    if spread >= 25.0 and spec > 10.0:
        regime: DivergenceRegime = "Smart-Money Accumulation"
    elif spread <= -25.0 and ret > 20.0:
        regime = "Crowded Retail Euphoria"
    elif spec > 15.0 and ret > 15.0:
        regime = "Aligned Bullish"
    elif spec < -15.0 and ret < -15.0:
        regime = "Aligned Bearish"
    else:
        regime = "Neutral / Mixed"

    return spread, regime


def compute_alpha_rank_score(conviction_score: int, divergence_spread: float) -> float:
    """
    Composite sort key: 70% conviction_score + 30% normalized positive divergence bonus.
    """
    conv = max(0.0, min(100.0, float(conviction_score)))
    pos_div_norm = max(0.0, min(100.0, (max(0.0, float(divergence_spread)) / 200.0) * 100.0))
    return round(0.70 * conv + 0.30 * pos_div_norm, 2)


def row_from_report(report: ConvictionReport) -> WatchlistRow:
    """Build a validated WatchlistRow directly from a completed ConvictionReport."""
    spread, regime = classify_divergence_regime(
        report.sentiment.specialist_sentiment,
        report.sentiment.retail_sentiment,
    )
    alpha_score = compute_alpha_rank_score(report.verdict.conviction_score, spread)
    return WatchlistRow(
        ticker=report.ticker,
        company_name=report.company_name,
        stance=report.verdict.stance,
        conviction_score=int(report.verdict.conviction_score),
        specialist_sentiment=round(float(report.sentiment.specialist_sentiment), 2),
        retail_sentiment=round(float(report.sentiment.retail_sentiment), 2),
        divergence_spread=spread,
        sentiment_velocity_7d=round(float(report.sentiment.sentiment_velocity_7d), 2),
        divergence_regime=regime,
        alpha_rank_score=alpha_score,
        current_price=report.fundamentals.current_price,
        forward_pe=report.fundamentals.forward_pe,
        return_1m_pct=report.fundamentals.return_1m_pct,
        post_volume=int(report.sentiment.post_volume),
        cache_hit=bool(report.cache_hit),
        status="OK",
        error_message=None,
        report_json=report.model_dump_json(),
    )


def run_watchlist_screener(
    tickers_input: Sequence[str] | str,
    preset_name: str = "Custom",
    bypass_cache: bool = False,
    db_path: Path = DEFAULT_DB_PATH,
    progress_callback: Optional[Callable[[int, int, WatchlistRow], None]] = None,
) -> WatchlistBatchResult:
    """
    Evaluate and rank 2..10 tickers side-by-side using cache-first execution,
    bounded worker concurrency (3 workers), serialized jittered X throttling, and
    a mid-batch X circuit breaker.
    """
    t_start = time.time()
    tickers, trunc_warn = parse_and_validate_tickers(tickers_input)
    batch_warnings: List[str] = [trunc_warn] if trunc_warn else []

    x_lock = threading.Lock()
    state_lock = threading.Lock()
    x_state: Dict[str, object] = {
        "tripped": False,
        "calls_made": 0,
        "has_cookies": bool(_get_secret("X_AUTH_TOKEN") and _get_secret("X_CT0")),
    }
    if not x_state["has_cookies"]:
        batch_warnings.append(
            "X (Twitter) cookies not configured; running screener batch across always-on Reddit, Google News RSS, and yfinance feeds."
        )

    def _process_single_ticker(sym: str) -> WatchlistRow:
        try:
            # 1. Cache-first report lookup (instant on warm 6h cache)
            if not bypass_cache:
                cached_rep_json = get_cached_report_json(sym, db_path=db_path)
                if cached_rep_json:
                    rep = ConvictionReport.model_validate_json(cached_rep_json)
                    rep.cache_hit = True
                    record_signal_from_report(rep, is_demo=False, db_path=db_path)
                    return row_from_report(rep)

            # 2. Quant compute & serialized X-safe multi-source ingestion
            fundamentals = compute_fundamental_snapshot(sym)

            with x_lock:
                skip_x_now = bool(x_state["tripped"] or not x_state["has_cookies"])
                if not skip_x_now:
                    if int(x_state["calls_made"]) > 0:
                        time.sleep(random.uniform(1.5, 2.5))
                    x_state["calls_made"] = int(x_state["calls_made"]) + 1

            bundle = ingest_ticker_sentiment(
                ticker=sym,
                force_refresh=bypass_cache,
                db_path=db_path,
                max_retail_tweets=35,
                skip_x=skip_x_now,
            )

            # Trip mid-batch circuit breaker immediately if X returned 429 or 403
            for st_src in bundle.source_statuses:
                if st_src.source == "x_twitter" and not st_src.ok and st_src.warning:
                    if any(code in st_src.warning for code in ("429", "403", "rate limit", "rejected")):
                        with state_lock:
                            x_state["tripped"] = True

            if fundamentals.current_price is None and bundle.current_price is not None:
                fundamentals.current_price = bundle.current_price

            telemetry = score_dual_lens_sentiment(bundle, db_path=db_path)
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

            ledger = ProvenanceLedger(run_id=f"screener_{sym}_{datetime.date.today().isoformat()}")
            catalysts, cat_model, cat_ai = _extract_catalysts_stage(sym, fundamentals.company_name, bundle, telemetry, ledger)
            debate, deb_model, deb_ai = _red_team_debate_stage(fundamentals, telemetry, catalysts, ledger)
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
            save_cached_report_json(sym, report.model_dump_json(), fetched_at=report.generated_at, db_path=db_path)
            record_signal_from_report(report, is_demo=False, db_path=db_path)
            return row_from_report(report)

        except Exception as exc:
            return WatchlistRow(
                ticker=sym,
                company_name=sym,
                stance="Error",
                conviction_score=0,
                specialist_sentiment=0.0,
                retail_sentiment=0.0,
                divergence_spread=0.0,
                sentiment_velocity_7d=0.0,
                divergence_regime="Neutral / Mixed",
                alpha_rank_score=0.0,
                status="ERROR",
                error_message=str(exc)[:180],
            )

    rows: List[WatchlistRow] = []
    total = len(tickers)
    completed = 0

    with ThreadPoolExecutor(max_workers=min(3, total)) as pool:
        future_map = {pool.submit(_process_single_ticker, sym): sym for sym in tickers}
        for fut in as_completed(future_map):
            row = fut.result()
            rows.append(row)
            completed += 1
            if progress_callback:
                try:
                    progress_callback(completed, total, row)
                except Exception:
                    pass

    # Sort primarily by status ("OK" first) then composite alpha_rank_score descending
    rows.sort(key=lambda r: (r.status == "OK", r.alpha_rank_score, r.conviction_score), reverse=True)

    tripped = bool(x_state["tripped"])
    if tripped:
        batch_warnings.append(
            "X (Twitter) mid-batch circuit breaker tripped on rate-limit/auth block; remaining tickers completed cleanly using Reddit, News, and yfinance."
        )

    return WatchlistBatchResult(
        preset_name=preset_name,
        tickers_requested=tickers,
        rows=rows,
        x_circuit_breaker_tripped=tripped,
        warnings=batch_warnings,
        elapsed_seconds=round(time.time() - t_start, 2),
    )
