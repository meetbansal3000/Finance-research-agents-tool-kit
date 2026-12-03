from __future__ import annotations

import datetime
from unittest.mock import patch

import pytest

from agents.conviction_pipeline import (
    CatalystExtractionResult,
    CatalystItem,
    ConvictionReport,
    InvestmentVerdict,
    RedTeamDebate,
    SentimentTelemetry,
    SideCase,
)
from agents.watchlist_screener import (
    WatchlistBatchResult,
    WatchlistRow,
    classify_divergence_regime,
    compute_alpha_rank_score,
    parse_and_validate_tickers,
    run_watchlist_screener,
)
from data.quant_compute import FundamentalSnapshot
from data.sentiment_ingest import IngestionBundle, SocialPost, SourceStatus
from reports.watchlist_memo import build_watchlist_csv, build_watchlist_pdf


def test_ticker_validation_bounds_and_hard_cap():
    with pytest.raises(ValueError):
        parse_and_validate_tickers("NVDA")

    tickers, warn = parse_and_validate_tickers("nvda, AMD, nvda, avgo, mu, tsm")
    assert tickers == ["NVDA", "AMD", "AVGO", "MU", "TSM"]
    assert warn is None

    twelve = [f"T{i}" for i in range(12)]
    capped, cap_warn = parse_and_validate_tickers(twelve)
    assert len(capped) == 10
    assert cap_warn is not None and "Hard-capped" in cap_warn


def test_divergence_regime_classification_edge_cases():
    # Edge Case 1: +40 specialist, -20 retail -> spread +60 (>= +25) and specialist > 10
    spread1, regime1 = classify_divergence_regime(specialist_sentiment=40.0, retail_sentiment=-20.0)
    assert spread1 == pytest.approx(60.0)
    assert regime1 == "Smart-Money Accumulation"

    # Edge Case 2: -30 specialist, +50 retail -> spread -80 (<= -25) and retail > 20
    spread2, regime2 = classify_divergence_regime(specialist_sentiment=-30.0, retail_sentiment=50.0)
    assert spread2 == pytest.approx(-80.0)
    assert regime2 == "Crowded Retail Euphoria"

    # Edge Case 3: +30 specialist, +30 retail -> both > +15
    spread3, regime3 = classify_divergence_regime(specialist_sentiment=30.0, retail_sentiment=30.0)
    assert spread3 == pytest.approx(0.0)
    assert regime3 == "Aligned Bullish"

    # Aligned Bearish: both < -15
    spread4, regime4 = classify_divergence_regime(specialist_sentiment=-25.0, retail_sentiment=-25.0)
    assert spread4 == pytest.approx(0.0)
    assert regime4 == "Aligned Bearish"

    # Neutral / Mixed
    _, regime5 = classify_divergence_regime(specialist_sentiment=8.0, retail_sentiment=5.0)
    assert regime5 == "Neutral / Mixed"


def test_watchlist_row_schema_alpha_score_and_batch_partial_failure(tmp_path):
    assert compute_alpha_rank_score(80, 100.0) == pytest.approx(0.70 * 80 + 0.30 * 50.0)

    def _fake_quant(sym: str) -> FundamentalSnapshot:
        if sym == "BADTICKER":
            raise RuntimeError("Invalid ticker symbol")
        return FundamentalSnapshot(
            ticker=sym,
            company_name=f"{sym} Corp",
            current_price=150.0,
            forward_pe=28.0,
            return_1m_pct=6.5,
        )

    def _fake_ingest(ticker: str, **kwargs) -> IngestionBundle:
        return IngestionBundle(
            ticker=ticker,
            company_name=f"{ticker} Corp",
            fetched_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            current_price=150.0,
            posts=[
                SocialPost(
                    id=f"p1_{ticker}",
                    source="google_news",
                    author="Reuters",
                    handle_or_outlet="Reuters",
                    text="Strong earnings beat and guidance raise.",
                    is_specialist=True,
                )
            ],
            source_statuses=[SourceStatus(source="google_news", ok=True, count=1)],
        )

    with patch("agents.watchlist_screener.compute_fundamental_snapshot", side_effect=_fake_quant), \
         patch("agents.watchlist_screener.ingest_ticker_sentiment", side_effect=_fake_ingest), \
         patch("agents.conviction_pipeline._call_structured_llm", return_value=(None, "deterministic-quant", False)):
        batch = run_watchlist_screener(
            tickers_input=["NVDA", "BADTICKER", "AMD"],
            preset_name="Custom",
            bypass_cache=True,
            db_path=tmp_path / "screener.db",
        )

    assert len(batch.rows) == 3
    by_sym = {r.ticker: r for r in batch.rows}
    assert by_sym["NVDA"].status == "OK"
    assert by_sym["AMD"].status == "OK"
    assert by_sym["BADTICKER"].status == "ERROR"
    assert "Invalid ticker" in (by_sym["BADTICKER"].error_message or "")
    # Verify OK rows sort ahead of ERROR row
    assert batch.rows[-1].ticker == "BADTICKER"


def test_watchlist_pdf_and_csv_export_to_temp_file(tmp_path):
    dummy_rep = ConvictionReport(
        ticker="NVDA",
        company_name="NVIDIA Corporation",
        fundamentals=FundamentalSnapshot(ticker="NVDA", company_name="NVIDIA Corporation", current_price=150.0, forward_pe=28.5, return_1m_pct=4.2),
        sentiment=SentimentTelemetry(retail_sentiment=-20.0, specialist_sentiment=40.0, overall_sentiment=15.0, divergence_flag="Smart-Money Accumulation", post_volume=25),
        catalysts=CatalystExtractionResult(
            catalysts=[CatalystItem(category="Earnings", headline="Datacenter demand beat", sentiment_impact="Bullish", citation="Reuters (2026-11-28)", summary="Strong growth.")],
            dominant_narrative="Strong institutional accumulation.",
        ),
        debate=RedTeamDebate(bull_thesis_points=["Strong FCF"], bear_thesis_points=["Valuation"], valuation_reality_checks=["Fwd P/E 28.5x"], narrative_vs_fundamentals_gap="Aligned."),
        verdict=InvestmentVerdict(
            conviction_score=84,
            stance="High-Conviction Buy",
            executive_thesis=["Strong institutional inflows.", "Margins expanding cleanly.", "Risk managed below $130."],
            bull_case=SideCase(probability_pct=70, arguments=["AI cycle leadership"]),
            bear_case=SideCase(probability_pct=30, arguments=["Multiple compression"]),
            invalidation_triggers=["Weekly close below $130"],
            citations=["Reuters (2026-11-28)"],
        ),
    )

    rows = [
        WatchlistRow(
            ticker="NVDA",
            company_name="NVIDIA Corporation",
            stance="High-Conviction Buy",
            conviction_score=84,
            specialist_sentiment=40.0,
            retail_sentiment=-20.0,
            divergence_spread=60.0,
            sentiment_velocity_7d=12.0,
            divergence_regime="Smart-Money Accumulation",
            alpha_rank_score=compute_alpha_rank_score(84, 60.0),
            current_price=150.0,
            forward_pe=28.5,
            return_1m_pct=4.2,
            post_volume=25,
            report_json=dummy_rep.model_dump_json(),
        ),
        WatchlistRow(
            ticker="MEME",
            company_name="Meme Stock Inc",
            stance="Crowded Risk / Avoid",
            conviction_score=32,
            specialist_sentiment=-30.0,
            retail_sentiment=50.0,
            divergence_spread=-80.0,
            sentiment_velocity_7d=-8.0,
            divergence_regime="Crowded Retail Euphoria",
            alpha_rank_score=compute_alpha_rank_score(32, -80.0),
            current_price=45.0,
            forward_pe=95.0,
            return_1m_pct=28.0,
            post_volume=60,
        ),
    ]
    batch = WatchlistBatchResult(preset_name="AI & Semis", tickers_requested=["NVDA", "MEME"], rows=rows, elapsed_seconds=4.5)

    csv_str = build_watchlist_csv(batch)
    assert "NVDA" in csv_str and "Smart-Money Accumulation" in csv_str
    assert "Crowded Retail Euphoria" in csv_str

    out_pdf = tmp_path / "watchlist_comparison.pdf"
    pdf_bytes = build_watchlist_pdf(batch, output_path=out_pdf)
    assert out_pdf.exists()
    assert pdf_bytes[:4] == b"%PDF"
    assert len(pdf_bytes) > 1500
