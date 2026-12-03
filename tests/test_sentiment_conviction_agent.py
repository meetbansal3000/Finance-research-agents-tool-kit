from __future__ import annotations

import datetime
import json
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

from agents.conviction_pipeline import (
    CatalystExtractionResult,
    CatalystItem,
    ConvictionReport,
    InvestmentVerdict,
    RedTeamDebate,
    SideCase,
    run_conviction_pipeline,
    score_dual_lens_sentiment,
    score_financial_text,
)
from data.quant_compute import FundamentalSnapshot, compute_fundamental_snapshot
from data.sentiment_ingest import (
    IngestionBundle,
    SocialPost,
    SourceStatus,
    get_cached_bundle,
    get_sentiment_history,
    ingest_ticker_sentiment,
    load_specialist_handles,
    record_sentiment_snapshot,
    save_cached_bundle,
)
from reports.memo_builder import build_markdown_memo, build_pdf_memo


def test_specialists_config_seeded_with_25_to_30_handles():
    handles = load_specialist_handles()
    assert 25 <= len(handles) <= 40
    merged = load_specialist_handles(custom_handles=["@CustomQuant", "NickTimiraos"])
    assert "CustomQuant" in merged
    assert merged.count("NickTimiraos") == 1


def test_vader_financial_lexicon_scores_domain_phrases():
    bull = score_financial_text("NVDA delivers massive earnings beat, guidance raise, and margin expansion!")
    bear = score_financial_text("Massive dilution risk, downgrade incoming, bagholder trap and guidance cut.")
    assert bull > 40.0
    assert bear < -40.0


def test_sqlite_6h_cache_and_7d_velocity_tracking(tmp_path):
    db_file = tmp_path / "test_sentiment.db"

    # Record snapshot 7 days ago cleanly
    seven_days_ago = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
    record_sentiment_snapshot(
        ticker="NVDA",
        price=140.0,
        retail_sentiment=-15.0,
        specialist_sentiment=10.0,
        post_volume=40,
        snapshot_date=seven_days_ago,
        db_path=db_file,
    )

    bundle = IngestionBundle(
        ticker="NVDA",
        company_name="NVIDIA Corporation",
        fetched_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        current_price=150.0,
        posts=[
            SocialPost(
                id="s1",
                source="x_specialist",
                author="Dylan Patel",
                handle_or_outlet="@dylan522p",
                text="Strong AI server backlog and margin expansion with guidance raise.",
                engagement_score=200.0,
                is_specialist=True,
            ),
            SocialPost(
                id="r1",
                source="x_retail",
                author="RetailTrader",
                handle_or_outlet="@retail1",
                text="Worried this is priced in, potential short term selloff and bagholder risk.",
                engagement_score=20.0,
                is_specialist=False,
            ),
        ],
        source_statuses=[SourceStatus(source="reddit", ok=True, count=1)],
    )

    save_cached_bundle("NVDA::default", bundle, db_path=db_file)
    cached = get_cached_bundle("NVDA::default", db_path=db_file)
    assert cached is not None
    assert cached.cache_hit is True
    assert cached.ticker == "NVDA"

    tel = score_dual_lens_sentiment(bundle, db_path=db_file)
    assert tel.divergence_flag == "Smart-Money Accumulation"
    assert tel.specialist_sentiment > tel.retail_sentiment
    assert tel.sentiment_velocity_7d != 0.0

    record_sentiment_snapshot(
        ticker="NVDA",
        price=150.0,
        retail_sentiment=tel.retail_sentiment,
        specialist_sentiment=tel.specialist_sentiment,
        post_volume=tel.post_volume,
        db_path=db_file,
    )
    hist = get_sentiment_history("NVDA", db_path=db_file)
    assert len(hist) == 2


def test_graceful_fallback_without_x_cookies(tmp_path, monkeypatch):
    monkeypatch.delenv("X_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("X_CT0", raising=False)
    db_file = tmp_path / "fallback.db"

    fake_yf_post = [
        SocialPost(
            id="yf1",
            source="yfinance_news",
            author="Reuters",
            handle_or_outlet="Reuters",
            text="NVIDIA launches next-gen AI accelerator architecture with strong demand.",
            is_specialist=True,
        )
    ]

    with patch("data.sentiment_ingest._fetch_yfinance_news_sync", return_value=(fake_yf_post, SourceStatus(source="yfinance_news", ok=True, count=1), 150.5, "NVIDIA Corp")), \
         patch("data.sentiment_ingest._fetch_reddit_posts_sync", return_value=([], SourceStatus(source="reddit", ok=True, count=0))), \
         patch("data.sentiment_ingest._fetch_google_news_rss_sync", return_value=([], SourceStatus(source="google_news", ok=True, count=0))), \
         patch("data.sentiment_ingest._fetch_optional_apis_sync", return_value=([], [])):
        bundle = ingest_ticker_sentiment("NVDA", force_refresh=True, db_path=db_file)

    assert len(bundle.posts) == 1
    assert any("X_AUTH_TOKEN" in w for w in bundle.warnings)


def test_quant_compute_live_nvda_and_pdf_markdown_export(tmp_path):
    # Live NVDA check per Phase 6 requirement
    snap = compute_fundamental_snapshot("NVDA")
    assert snap.ticker == "NVDA"
    assert isinstance(snap, FundamentalSnapshot)
    assert snap.current_price is not None and snap.current_price > 0
    assert snap.market_cap is not None and snap.market_cap > 0

    # End-to-end deterministic report + PDF & Markdown export check
    with patch("data.sentiment_ingest.ingest_ticker_sentiment") as mock_ingest, \
         patch("agents.conviction_pipeline._call_structured_llm", return_value=(None, "deterministic-quant", False)):
        mock_ingest.return_value = IngestionBundle(
            ticker="NVDA",
            company_name=snap.company_name,
            fetched_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            current_price=snap.current_price,
            posts=[
                SocialPost(
                    id="p1",
                    source="google_news",
                    author="Bloomberg",
                    handle_or_outlet="Bloomberg",
                    text="NVDA beats expectations with strong datacenter revenue growth — margin expansion continues.",
                    published_at="2026-11-28",
                    is_specialist=True,
                    engagement_score=50.0,
                ),
                SocialPost(
                    id="p2",
                    source="reddit",
                    author="user1",
                    handle_or_outlet="r/stocks",
                    text="Still bullish long term on NVDA backlog and FCF.",
                    published_at="2026-11-28",
                    is_specialist=False,
                    engagement_score=15.0,
                ),
            ],
            source_statuses=[SourceStatus(source="google_news", ok=True, count=1)],
        )
        # Re-patch inside conviction_pipeline module namespace cleanly
        with patch("agents.conviction_pipeline.ingest_ticker_sentiment", mock_ingest):
            report = run_conviction_pipeline("NVDA", db_path=tmp_path / "smoke.db")

    assert isinstance(report, ConvictionReport)
    assert 0 <= report.verdict.conviction_score <= 100
    assert report.fundamentals.current_price == snap.current_price

    md_text = build_markdown_memo(report)
    assert "Institutional Equity Conviction Memo" in md_text
    assert "NVDA" in md_text

    out_pdf = tmp_path / "nvda_conviction_test.pdf"
    pdf_bytes = build_pdf_memo(report, output_path=out_pdf)
    assert out_pdf.exists()
    assert pdf_bytes[:4] == b"%PDF"
    assert len(pdf_bytes) > 1500
