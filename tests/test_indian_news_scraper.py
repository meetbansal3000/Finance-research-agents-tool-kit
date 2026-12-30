"""Tests for Indian financial news channels & scrapers."""

from __future__ import annotations

import asyncio

import httpx

from terminal.providers.multi_news import MultiSourceNewsProvider
from tools.google_news_scraper import (
    Article,
    GoogleNewsScraper,
    classify_catalysts,
    extract_tickers_from_text,
    get_cached_market_news_intel,
    score_headline_sentiment,
)


def test_indian_ticker_and_catalyst_extraction():
    headline = "Reliance Industries and HDFC Bank rally as RBI holds repo rate steady; FII buying lifts Nifty"
    tickers = extract_tickers_from_text(headline, region="IN")
    assert "RELIANCE.NS" in tickers
    assert "HDFCBANK.NS" in tickers
    assert "^NSEI" in tickers

    cats = classify_catalysts(headline)
    assert "MACRO" in cats
    assert "FII_DII_FLOWS" in cats

    hl2 = "NSE:INFY bagged $450M order win; HAL gains on SEBI approval"
    tickers2 = extract_tickers_from_text(hl2, region="IN")
    assert "INFY.NS" in tickers2
    assert "HAL.NS" in tickers2
    assert "GUIDANCE" in classify_catalysts(hl2)
    assert "REGULATORY" in classify_catalysts(hl2)
    assert score_headline_sentiment("HAL bagged huge order win, shares rally") > 0.2


def test_indian_rss_channels_and_cache(monkeypatch, tmp_path):
    sample_rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>ET Markets</title>
    <item>
      <title>Infosys shares rally after strong Q3 results and dividend announcement</title>
      <link>https://economictimes.indiatimes.com/example</link>
      <pubDate>Tue, 29 Dec 2026 09:30:00 +0530</pubDate>
    </item>
    <item>
      <title>TCS announces share buyback as FII buying boosts IT stocks</title>
      <link>https://economictimes.indiatimes.com/example2</link>
      <pubDate>Tue, 29 Dec 2026 10:00:00 +0530</pubDate>
    </item>
    </channel></rss>"""

    def _fake_get(self, url, **kwargs):
        return httpx.Response(200, text=sample_rss, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.Client, "get", _fake_get)

    cache_file = tmp_path / "google_news_cache_in.json"
    intel = get_cached_market_news_intel(
        topics=("BUSINESS",),
        known_universe={"INFY.NS", "TCS.NS"},
        cache_path=str(cache_file),
        force_refresh=True,
        region="IN",
    )
    assert intel["region"] == "IN"
    assert intel["article_count"] >= 2
    assert "INFY.NS" in intel["discovered_tickers"]
    assert "TCS.NS" in intel["discovered_tickers"]
    assert cache_file.is_file()


def test_multi_news_provider_uses_indian_locale_for_ns_symbols(tmp_path):
    from terminal.cache import SQLiteTTLCache

    seen_urls = []

    class _FakeAsyncClient:
        is_closed = False

        async def get(self, url, **kwargs):
            seen_urls.append(str(url))
            xml = """<?xml version="1.0"?><rss version="2.0"><channel>
            <item><title>Reliance Industries expands green energy capacity - Economic Times</title>
            <link>https://example.com/1</link><source>Economic Times</source></item>
            </channel></rss>"""
            return httpx.Response(200, text=xml, request=httpx.Request("GET", str(url)))

        async def aclose(self):
            pass

    prov = MultiSourceNewsProvider(
        cache=SQLiteTTLCache(str(tmp_path / "news_cache.db")),
        client=_FakeAsyncClient(),  # type: ignore[arg-type]
    )
    res = asyncio.run(prov.get_rss_news("RELIANCE.NS", limit=5))
    assert len(res["items"]) >= 1
    assert any("gl=IN" in u and "ceid=IN:en" in u for u in seen_urls)
    assert any("region=IN" in u for u in seen_urls)
