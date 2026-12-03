from __future__ import annotations

import datetime
from pathlib import Path

import pandas as pd
import pytest

from analytics.backtest_engine import evaluate_signals, run_signal_backtest
from data.signal_ledger import (
    clear_demo_signals,
    load_signals,
    record_signal,
    seed_demo_signals,
)
from reports.backtest_memo import build_backtest_csv, build_backtest_pdf


def test_signal_ledger_upsert_deduplication_and_demo_toggle(tmp_path):
    db_file = tmp_path / "signals.db"
    today = datetime.date.today().isoformat()

    # Repeated same-day click updates cleanly rather than creating duplicate rows
    record_signal(
        ticker="NVDA",
        entry_price=145.0,
        conviction_score=70,
        stance="Accumulate / Watchlist",
        retail_sentiment=10.0,
        specialist_sentiment=38.0,
        signal_date=today,
        db_path=db_file,
    )
    record_signal(
        ticker="NVDA",
        entry_price=148.0,
        conviction_score=82,
        stance="High-Conviction Buy",
        retail_sentiment=-12.0,
        specialist_sentiment=42.0,
        signal_date=today,
        db_path=db_file,
    )

    live_rows = load_signals(include_demo=False, db_path=db_file)
    assert len(live_rows) == 1
    assert live_rows[0].conviction_score == 82
    assert live_rows[0].divergence_regime == "Smart-Money Accumulation"


def test_zero_lookahead_weekend_alignment_and_pending_handling():
    # Create clean trading-day Close series (Mon-Fri across 30+ trading days, skipping weekends)
    bdays = pd.bdate_range("2026-08-03", periods=40)  # Aug 3, 2026 is Monday
    nvda_close = pd.Series([100.0 + i for i in range(len(bdays))], index=bdays)
    spy_close = pd.Series([500.0 + 0.5 * i for i in range(len(bdays))], index=bdays)

    # Signal recorded on Saturday 2026-08-08 -> must align to Monday 2026-08-10 (index 5 -> price 105.0)
    rec_sat = record_signal.__globals__["SignalRecord"](
        signal_date="2026-08-08",
        run_timestamp="2026-08-08T12:00:00+00:00",
        ticker="NVDA",
        entry_price=105.0,
        conviction_score=85,
        stance="High-Conviction Buy",
        retail_sentiment=-15.0,
        specialist_sentiment=40.0,
        divergence_spread=55.0,
        divergence_regime="Smart-Money Accumulation",
    )

    # Signal recorded near end of series -> fewer than 5 trading days left -> MUST stay Pending
    last_day_str = bdays[-2].strftime("%Y-%m-%d")
    rec_recent = record_signal.__globals__["SignalRecord"](
        signal_date=last_day_str,
        run_timestamp=f"{last_day_str}T12:00:00+00:00",
        ticker="NVDA",
        entry_price=138.0,
        conviction_score=75,
        stance="Accumulate / Watchlist",
        retail_sentiment=10.0,
        specialist_sentiment=30.0,
        divergence_spread=20.0,
        divergence_regime="Neutral / Mixed",
    )

    summary = evaluate_signals(
        [rec_sat, rec_recent],
        benchmark_ticker="SPY",
        horizon_days=21,
        price_map={"NVDA": nvda_close, "SPY": spy_close},
    )

    sat_out, rec_out = summary.outcomes[0], summary.outcomes[1]
    assert sat_out.entry_date_aligned == "2026-08-10"
    assert sat_out.entry_price == pytest.approx(105.0)
    assert sat_out.status_7d == "Matured"
    assert sat_out.status_30d == "Matured"
    assert sat_out.return_30d_pct == pytest.approx(((126.0 / 105.0) - 1.0) * 100.0, abs=0.05)
    assert sat_out.alpha_30d_pct is not None and sat_out.alpha_30d_pct > 0

    assert rec_out.status_7d == "Pending"
    assert rec_out.status_30d == "Pending"
    assert rec_out.return_7d_pct is None
    assert rec_out.return_30d_pct is None


def test_live_yfinance_demo_seeder_today_pending_and_pdf_export(tmp_path):
    db_file = tmp_path / "live_bt.db"

    # 1. Seed 25 historical demo signals (45-90 days ago)
    inserted = seed_demo_signals(db_path=db_file)
    assert inserted == 25

    # 2. Add a live signal dated TODAY -> must report Pending for 7d and 30d horizons
    today_str = datetime.date.today().isoformat()
    record_signal(
        ticker="NVDA",
        entry_price=150.0,
        conviction_score=80,
        stance="High-Conviction Buy",
        retail_sentiment=-10.0,
        specialist_sentiment=40.0,
        signal_date=today_str,
        is_demo=False,
        db_path=db_file,
    )

    # 3. Run backtest against live yfinance data (auto_adjust=True / Close)
    summary = run_signal_backtest(
        include_demo=True,
        benchmark_ticker="SPY",
        horizon_days=21,
        db_path=db_file,
    )

    assert summary.total_signals == 26
    assert summary.matured_count >= 15
    assert summary.pending_count >= 1

    today_outcome = next(o for o in summary.outcomes if o.signal_date == today_str and not o.is_demo)
    assert today_outcome.status_7d == "Pending"
    assert today_outcome.status_30d == "Pending"
    assert today_outcome.return_7d_pct is None
    assert today_outcome.return_30d_pct is None

    # 4. Export CSV & Backtest Summary PDF to temp file
    csv_text = build_backtest_csv(summary)
    assert "NVDA" in csv_text and "Smart-Money Accumulation" in csv_text

    out_pdf = tmp_path / "backtest_summary.pdf"
    pdf_bytes = build_backtest_pdf(summary, output_path=out_pdf)
    assert out_pdf.exists()
    assert pdf_bytes[:4] == b"%PDF"
    assert len(pdf_bytes) > 1500

    # 5. Clear demo rows leaves strictly today's 1 live signal
    cleared = clear_demo_signals(db_path=db_file)
    assert cleared == 25
    remaining = load_signals(include_demo=True, db_path=db_file)
    assert len(remaining) == 1 and not remaining[0].is_demo
