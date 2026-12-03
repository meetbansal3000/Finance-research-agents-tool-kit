"""
data/signal_ledger.py - Persistent Signal Ledger & Day-1 Demo Seeder
Delegates all persistence cleanly through `get_storage()` (`data/storage.py`),
supporting Supabase PostgreSQL in production and Local SQLite fallback seamlessly.
"""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import yfinance as yf
from pydantic import BaseModel, Field

from data.storage import DEFAULT_DB_PATH, get_storage


class SignalRecord(BaseModel):
    """Validated row stored in the persistent signal_ledger table."""

    id: Optional[int] = None
    signal_date: str  # YYYY-MM-DD
    run_timestamp: str  # ISO UTC
    ticker: str
    entry_price: Optional[float] = None
    conviction_score: int = Field(ge=0, le=100)
    stance: str
    retail_sentiment: float = Field(ge=-100.0, le=100.0)
    specialist_sentiment: float = Field(ge=-100.0, le=100.0)
    divergence_spread: float = Field(ge=-200.0, le=200.0)
    divergence_regime: str
    sentiment_velocity_7d: float = 0.0
    is_demo: bool = False


def classify_signal_regime(specialist_sentiment: float, retail_sentiment: float) -> tuple[float, str]:
    """Deterministic divergence classification shared cleanly across screener & signal ledger."""
    spec = max(-100.0, min(100.0, float(specialist_sentiment)))
    ret = max(-100.0, min(100.0, float(retail_sentiment)))
    spread = round(max(-200.0, min(200.0, spec - ret)), 2)

    if spread >= 25.0 and spec > 10.0:
        regime = "Smart-Money Accumulation"
    elif spread <= -25.0 and ret > 20.0:
        regime = "Crowded Retail Euphoria"
    elif spec > 15.0 and ret > 15.0:
        regime = "Aligned Bullish"
    elif spec < -15.0 and ret < -15.0:
        regime = "Aligned Bearish"
    else:
        regime = "Neutral / Mixed"
    return spread, regime


def record_signal(
    ticker: str,
    entry_price: Optional[float],
    conviction_score: int,
    stance: str,
    retail_sentiment: float,
    specialist_sentiment: float,
    sentiment_velocity_7d: float = 0.0,
    signal_date: Optional[str] = None,
    run_timestamp: Optional[str] = None,
    divergence_spread: Optional[float] = None,
    divergence_regime: Optional[str] = None,
    is_demo: bool = False,
    db_path: Path = DEFAULT_DB_PATH,
) -> SignalRecord:
    """
    Upsert a signal snapshot keyed by `(ticker, signal_date, is_demo)` via `get_storage()`.
    """
    sym = (ticker or "").strip().upper()
    sig_date = signal_date or datetime.date.today().isoformat()
    run_ts = run_timestamp or datetime.datetime.now(datetime.timezone.utc).isoformat()

    comp_spread, comp_regime = classify_signal_regime(specialist_sentiment, retail_sentiment)
    spread_val = float(divergence_spread) if divergence_spread is not None else comp_spread
    regime_val = divergence_regime or comp_regime

    rec = SignalRecord(
        signal_date=sig_date,
        run_timestamp=run_ts,
        ticker=sym,
        entry_price=round(float(entry_price), 4) if entry_price is not None else None,
        conviction_score=max(0, min(100, int(conviction_score))),
        stance=str(stance),
        retail_sentiment=round(float(retail_sentiment), 2),
        specialist_sentiment=round(float(specialist_sentiment), 2),
        divergence_spread=round(float(spread_val), 2),
        divergence_regime=str(regime_val),
        sentiment_velocity_7d=round(float(sentiment_velocity_7d), 2),
        is_demo=bool(is_demo),
    )

    storage = get_storage(db_path=db_path)
    storage.record_signal(rec.model_dump(exclude={"id"}))
    return rec


def record_signal_from_report(
    report: Any,
    is_demo: bool = False,
    db_path: Path = DEFAULT_DB_PATH,
) -> Optional[SignalRecord]:
    """Convenience auto-hook accepting a `ConvictionReport` object cleanly."""
    try:
        return record_signal(
            ticker=report.ticker,
            entry_price=report.fundamentals.current_price,
            conviction_score=int(report.verdict.conviction_score),
            stance=str(report.verdict.stance),
            retail_sentiment=float(report.sentiment.retail_sentiment),
            specialist_sentiment=float(report.sentiment.specialist_sentiment),
            sentiment_velocity_7d=float(report.sentiment.sentiment_velocity_7d),
            is_demo=is_demo,
            db_path=db_path,
        )
    except Exception:
        return None


def fetch_signals(
    include_demo: bool = False,
    db_path: Path = DEFAULT_DB_PATH,
) -> List[SignalRecord]:
    """Load persisted signal_ledger rows sorted newest-first via `get_storage()`."""
    raw_rows = get_storage(db_path=db_path).fetch_signals(include_demo=include_demo)
    return [SignalRecord.model_validate(r) for r in raw_rows]


def load_signals(
    include_demo: bool = False,
    db_path: Path = DEFAULT_DB_PATH,
) -> List[SignalRecord]:
    """Backwards-compatible alias for `fetch_signals`."""
    return fetch_signals(include_demo=include_demo, db_path=db_path)


def clear_demo_signals(db_path: Path = DEFAULT_DB_PATH) -> int:
    """Remove all seeded demo signals (`is_demo = True`) cleanly via `get_storage()`."""
    return get_storage(db_path=db_path).clear_demo_signals()


def seed_demo_signals(db_path: Path = DEFAULT_DB_PATH) -> int:
    """
    Seed 25 realistic historical signals dated 45-90 days ago across 8 liquid US tickers
    (`NVDA`, `MSFT`, `AAPL`, `AMZN`, `META`, `TSLA`, `AMD`, `JPM`) with `is_demo=True`
    so backtesting charts, IC, and attribution tables work immediately on Day 1.
    """
    today = datetime.date.today()
    demo_specs = [
        (90, "NVDA", 84, "High-Conviction Buy", 44.0, -18.0, 12.5),
        (88, "MSFT", 78, "High-Conviction Buy", 36.0, 4.0, 7.0),
        (86, "AAPL", 64, "Accumulate / Watchlist", 22.0, 20.0, 3.0),
        (84, "AMZN", 75, "High-Conviction Buy", 38.0, 6.0, 9.5),
        (82, "META", 81, "High-Conviction Buy", 41.0, 19.0, 11.0),
        (80, "TSLA", 34, "Crowded Risk / Avoid", -28.0, 48.0, -9.0),
        (78, "AMD", 56, "Neutral", 18.0, 22.0, 2.0),
        (76, "JPM", 72, "Accumulate / Watchlist", 32.0, -8.0, 6.5),
        (73, "NVDA", 79, "High-Conviction Buy", 46.0, 28.0, 8.0),
        (71, "TSLA", 38, "Crowded Risk / Avoid", -22.0, 44.0, -7.5),
        (69, "AMZN", 77, "High-Conviction Buy", 40.0, 10.0, 8.5),
        (67, "AMD", 39, "Crowded Risk / Avoid", -24.0, -28.0, -11.0),
        (65, "MSFT", 74, "Accumulate / Watchlist", 29.0, 0.0, 5.0),
        (63, "META", 76, "High-Conviction Buy", 35.0, 24.0, 7.2),
        (60, "AAPL", 58, "Neutral", 12.0, 10.0, 1.5),
        (58, "JPM", 73, "Accumulate / Watchlist", 34.0, -4.0, 6.0),
        (56, "NVDA", 86, "High-Conviction Buy", 52.0, 16.0, 14.0),
        (54, "TSLA", 42, "Crowded Risk / Avoid", -18.0, 38.0, -6.0),
        (52, "AMD", 62, "Accumulate / Watchlist", 26.0, -6.0, 9.0),
        (50, "AMZN", 68, "Accumulate / Watchlist", 24.0, 21.0, 4.5),
        (49, "META", 71, "Accumulate / Watchlist", 31.0, 22.0, 5.8),
        (48, "MSFT", 80, "High-Conviction Buy", 39.0, 8.0, 8.2),
        (47, "AAPL", 44, "Neutral", -20.0, -24.0, -8.0),
        (46, "JPM", 66, "Accumulate / Watchlist", 20.0, 17.0, 3.4),
        (45, "NVDA", 82, "High-Conviction Buy", 48.0, 12.0, 10.5),
    ]

    tickers = sorted({row[1] for row in demo_specs})
    start_dt = (today - datetime.timedelta(days=98)).isoformat()
    end_dt = (today + datetime.timedelta(days=1)).isoformat()

    price_lookup: Dict[str, Any] = {}
    try:
        df = yf.download(tickers, start=start_dt, end=end_dt, auto_adjust=True, group_by="ticker", progress=False)
        for sym in tickers:
            try:
                if hasattr(df.columns, "levels") and sym in df.columns.get_level_values(0):
                    s = df[sym]["Close"].dropna()
                    s.index = s.index.tz_localize(None).normalize() if getattr(s.index, "tz", None) else s.index.normalize()
                    price_lookup[sym] = s
            except Exception:
                pass
    except Exception:
        price_lookup = {}

    fallback_px = {
        "NVDA": 140.0, "MSFT": 420.0, "AAPL": 225.0, "AMZN": 205.0,
        "META": 570.0, "TSLA": 280.0, "AMD": 150.0, "JPM": 230.0,
    }

    inserted = 0
    for days_ago, sym, conv, stance, spec, ret, vel in demo_specs:
        sig_dt = (today - datetime.timedelta(days=days_ago)).isoformat()
        entry_px = fallback_px.get(sym, 100.0)
        if sym in price_lookup and not price_lookup[sym].empty:
            ser = price_lookup[sym]
            idx_pos = ser.index.searchsorted(datetime.datetime.fromisoformat(sig_dt))
            if idx_pos < len(ser):
                entry_px = round(float(ser.iloc[idx_pos]), 2)
            else:
                entry_px = round(float(ser.iloc[-1]), 2)

        record_signal(
            ticker=sym,
            entry_price=entry_px,
            conviction_score=conv,
            stance=stance,
            retail_sentiment=ret,
            specialist_sentiment=spec,
            sentiment_velocity_7d=vel,
            signal_date=sig_dt,
            run_timestamp=f"{sig_dt}T16:00:00+00:00",
            is_demo=True,
            db_path=db_path,
        )
        inserted += 1

    return inserted
