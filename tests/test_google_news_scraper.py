"""Unit tests for Oxylabs Google News Scraper and AI Portfolio Manager due diligence."""

from __future__ import annotations

from unittest.mock import patch

from tools.ai_portfolio_committee import AIPortfolioCommittee
from tools.auto_portfolio_manager import AutoPilotConfig, audit_candidate_reasoning
from tools.google_news_scraper import (
    Article,
    GoogleNewsHTMLParser,
    GoogleNewsScraper,
    aggregate_ticker_news_signals,
    extract_tickers_from_text,
)


def test_oxylabs_html_parser_extracts_articles_tickers_and_catalysts():
    sample_html = """
    <html><body>
      <c-wiz class="PO9Zff Ccj79 kUVvS">
        <a class="gPFEn" href="./articles/abc123">Nvidia (NVDA) surges on record AI chip earnings beat</a>
        <div class="vr1PYe">Reuters</div>
        <time datetime="2026-12-08T12:00:00Z"></time>
      </c-wiz>
      <c-wiz class="PO9Zff Ccj79 kUVvS">
        <a class="gPFEn" href="./articles/def456">CEO warns SEC probe and lawsuit hit Tesla ($TSLA)</a>
        <div class="vr1PYe">Bloomberg</div>
      </c-wiz>
    </body></html>
    """
    parser = GoogleNewsHTMLParser()
    articles = parser.parse(sample_html, topic="BUSINESS")
    assert len(articles) == 2
    assert articles[0].tickers == ["NVDA"]
    assert articles[0].sentiment_score > 0.2
    assert "EARNINGS" in articles[0].catalysts
    assert "AI_PRODUCT" in articles[0].catalysts
    assert articles[0].url == "https://news.google.com/articles/abc123"

    assert articles[1].tickers == ["TSLA"]
    assert articles[1].sentiment_score < -0.2
    assert "REGULATORY" in articles[1].catalysts
    assert "LITIGATION_RISK" in articles[1].catalysts


def test_extract_tickers_filters_financial_stopwords():
    text = "CEO and CFO say SEC, FED, GDP, IPO, and AI ETFs boost Microsoft and $AAPL"
    tickers = extract_tickers_from_text(text, known_universe={"MSFT", "AAPL", "NVDA"})
    assert "MSFT" in tickers
    assert "AAPL" in tickers
    for bad in ("CEO", "CFO", "SEC", "FED", "GDP", "IPO", "AI"):
        assert bad not in tickers


def test_rss_fallback_when_html_scrape_fails():
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Apple (AAPL) beats quarterly revenue forecast - CNBC</title>
        <link>https://example.com/aapl-news</link>
        <pubDate>Tue, 08 Dec 2026 10:00:00 GMT</pubDate>
      </item>
    </channel></rss>
    """
    scraper = GoogleNewsScraper()
    parsed = scraper._parse_rss_xml(rss_xml, topic="BUSINESS", scrape_method="google_news_rss_fallback")
    assert len(parsed) == 1
    assert parsed[0].title == "Apple (AAPL) beats quarterly revenue forecast"
    assert parsed[0].source == "CNBC"
    assert "AAPL" in parsed[0].tickers
    assert "EARNINGS" in parsed[0].catalysts

    agg = aggregate_ticker_news_signals(parsed)
    assert agg["AAPL"]["news_bias"] == "BULLISH_NEWS"
    assert agg["AAPL"]["news_count"] == 1


def test_due_diligence_never_trades_on_news_alone():
    cfg = AutoPilotConfig(
        enable_mc_decision_engine=True,
        enable_ai_committee_gate=True,
        enable_news_due_diligence=True,
    )
    # 1. Bullish news CANNOT override weak technicals/MC (falling knife)
    hype_only_op = {
        "ticker": "HYPE",
        "bias": "LONG",
        "already_open": False,
        "trend": "DOWNTREND",
        "momentum_score": 20,
        "rsi14": 25.0,
        "mc_verdict": "MC_REJECT",
        "mc_prob_profit_pct": 41.0,
        "mc_expected_return_pct": -2.0,
        "mc_expected_pnl_usd": -450.0,
        "mc_sharpe_est": -0.2,
        "news_count": 4,
        "news_sentiment": 0.75,
        "news_bias": "BULLISH_NEWS",
        "news_catalysts": ["AI_PRODUCT"],
    }
    res_hype = audit_candidate_reasoning(hype_only_op, cfg)
    assert res_hype["eligible"] is False
    assert any("MC verdict" in f for f in res_hype["failures"])

    # 2. Strong quant/MC setup WITH severe bearish news is flagged unless AI Committee confirms
    bearish_news_op = {
        "ticker": "NVDA",
        "bias": "LONG",
        "already_open": False,
        "trend": "UPTREND",
        "momentum_score": 72,
        "rsi14": 58.0,
        "mc_verdict": "MC_STRONG_BUY",
        "mc_prob_profit_pct": 62.0,
        "mc_expected_return_pct": 4.2,
        "mc_expected_pnl_usd": 1200.0,
        "mc_sharpe_est": 0.45,
        "news_count": 3,
        "news_sentiment": -0.52,
        "news_bias": "BEARISH_NEWS",
        "news_catalysts": ["LITIGATION_RISK"],
    }
    res_flag = audit_candidate_reasoning(bearish_news_op, cfg)
    assert res_flag["eligible"] is False
    assert any("News due diligence flag" in f for f in res_flag["failures"])

    # 3. If AI Committee explicitly confirms after due diligence, it passes
    res_confirmed = audit_candidate_reasoning(
        bearish_news_op,
        cfg,
        ai_committee={"portfolio_stance": "NEUTRAL", "candidate_verdicts": {"NVDA": {"verdict": "BUY_CONFIRMED"}}},
    )
    assert res_confirmed["eligible"] is True


def test_ai_committee_deterministic_fallback_vetoes_severe_negative_news(tmp_path):
    cache_file = tmp_path / "ai_cache.json"
    comm = AIPortfolioCommittee(cache_path=str(cache_file))
    opps = [
        {
            "ticker": "TSLA",
            "bias": "LONG",
            "already_open": False,
            "committee_verdict": "APPROVED",
            "mc_verdict": "MC_BUY",
            "spot_price": 250.0,
            "pop_cf_pct": 58.0,
            "expected_pnl_usd": 800.0,
            "cf_var_99_pct": 6.5,
            "rsi14": 54.0,
            "trend": "UPTREND",
            "momentum_score": 65,
            "news_sentiment": -0.48,
            "news_bias": "BEARISH_NEWS",
            "news_catalysts": ["REGULATORY", "LITIGATION_RISK"],
            "news_headlines": ["SEC probe and lawsuit hit Tesla"],
        }
    ]
    with patch.object(comm, "_call_fast_llm_json", return_value={}):
        out = comm.run_llm_committee_review(
            evaluations=[],
            opportunities=opps,
            quant_summary={"var_report": {"var_99_pct": 1.8, "cvar_99_dollar": 18000.0}, "options_summary": {}},
        )
    assert out["candidate_verdicts"]["TSLA"]["verdict"] == "VETO"
    assert "News=-0.48" in out["candidate_verdicts"]["TSLA"]["reason"]
