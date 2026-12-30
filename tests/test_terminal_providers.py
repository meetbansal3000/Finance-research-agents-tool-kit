"""Offline tests for Alpaca, Finnhub, SEC EDGAR (edgartools), and FRED providers."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pandas as pd

from terminal.cache import AsyncTokenBucket, SQLiteTTLCache
from terminal.config import TerminalConfig
from terminal.providers import edgar_provider as edgar_mod
from terminal.providers.alpaca_feed import (
    ALPACA_TIMEFRAMES,
    AlpacaMarketProvider,
    AlpacaStreamClient,
    normalize_timeframe,
)
from terminal.providers.edgar_provider import EdgarProvider
from terminal.providers.finnhub_feed import FinnhubProvider
from terminal.providers.fred_provider import FredProvider
from terminal.providers.multi_news import MultiSourceNewsProvider


def _make_config(tmp_path: Path, **overrides) -> TerminalConfig:
    defaults = dict(
        cache_db=tmp_path / "provider_cache.db",
        alpaca_api_key="test-alpaca-key",
        alpaca_secret_key="test-alpaca-secret",
        finnhub_api_key="",
        fred_api_key="",
        alpaca_rpm=6000,
        alpaca_burst=50,
        finnhub_rpm=6000,
        finnhub_burst=50,
        edgar_rpm=6000,
        edgar_burst=50,
        fred_rpm=6000,
        fred_burst=50,
    )
    defaults.update(overrides)
    return TerminalConfig(**defaults)


def test_alpaca_provider_equity_crypto_bars_news_and_cache(tmp_path):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, dict(request.url.params)))
        if request.url.path == "/v2/stocks/SPY/bars":
            return httpx.Response(
                200,
                json={
                    "bars": [
                        {
                            "t": "2026-12-22T14:30:00Z",
                            "o": 590.0,
                            "h": 593.5,
                            "l": 589.2,
                            "c": 592.1,
                            "v": 1500000,
                        },
                        {
                            "t": "2026-12-23T14:30:00Z",
                            "o": 592.5,
                            "h": 595.0,
                            "l": 591.8,
                            "c": 594.4,
                            "v": 1750000,
                        },
                    ]
                },
            )
        if request.url.path == "/v1beta3/crypto/us/bars":
            return httpx.Response(
                200,
                json={
                    "bars": {
                        "BTC/USD": [
                            {
                                "t": "2026-12-23T00:00:00Z",
                                "o": 94000.0,
                                "h": 95200.0,
                                "l": 93500.0,
                                "c": 94800.0,
                                "v": 12.4,
                            }
                        ]
                    }
                },
            )
        if request.url.path == "/v1beta1/news":
            return httpx.Response(
                200,
                json={
                    "news": [
                        {
                            "id": 9001,
                            "headline": "SPY closes at record high on strong volume",
                            "summary": "Broad market rally led by tech.",
                            "source": "benzinga",
                            "url": "https://example.local/news/9001",
                            "created_at": "2026-12-23T21:00:00Z",
                            "symbols": ["SPY"],
                        }
                    ]
                },
            )
        return httpx.Response(404, json={"message": "not found"})

    async def _run():
        cfg = _make_config(tmp_path)
        cache = SQLiteTTLCache(cfg.cache_db)
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = AlpacaMarketProvider(config=cfg, cache=cache, client=client)

            eq = await provider.get_bars("SPY", timeframe="1D", limit=10)
            assert eq["symbol"] == "SPY"
            assert eq["source"] == "alpaca"
            assert len(eq["bars"]) == 2
            assert eq["bars"][0].close == 592.1
            assert eq["bars"][1].close == 594.4

            # Second call hits SQLite cache (no additional HTTP call)
            eq_cached = await provider.get_bars("SPY", timeframe="1D", limit=10)
            assert len(eq_cached["bars"]) == 2

            crypto = await provider.get_bars("BTC/USD", timeframe="1h", limit=10)
            assert crypto["symbol"] == "BTC/USD"
            assert len(crypto["bars"]) == 1
            assert crypto["bars"][0].close == 94800.0

            news = await provider.get_news("SPY", limit=5)
            assert news["enabled"] is True
            assert len(news["items"]) == 1
            assert news["items"][0].headline == "SPY closes at record high on strong volume"

            # Verify stream parser handles trade + quote frames offline
            stream = AlpacaStreamClient(config=cfg)
            ticks = stream.parse_messages(
                '[{"T":"t","S":"BTC/USD","p":95100.5,"s":0.25,"t":"2026-12-23T21:05:00Z"}]',
                asset_class="crypto",
            )
            assert len(ticks) == 1
            assert ticks[0].symbol == "BTC/USD"
            assert ticks[0].price == 95100.5
        cache.close()

    asyncio.run(_run())
    # Exactly 3 HTTP calls: SPY bars (cached on 2nd), BTC/USD bars, SPY news
    assert len(calls) == 3


def test_alpaca_provider_missing_keys_graceful(tmp_path):
    async def _run():
        cfg = _make_config(tmp_path, alpaca_api_key="", alpaca_secret_key="")
        cache = SQLiteTTLCache(cfg.cache_db)
        provider = AlpacaMarketProvider(config=cfg, cache=cache)
        bars_res = await provider.get_bars("SPY", timeframe="1D", limit=5)
        news_res = await provider.get_news("SPY", limit=5)
        assert bars_res["bars"] == []
        assert len(bars_res["warnings"]) == 1
        assert news_res["enabled"] is False
        assert news_res["items"] == []
        cache.close()

    asyncio.run(_run())


def test_finnhub_graceful_degradation_and_mocked_bundle(tmp_path):
    async def _run_disabled():
        cfg = _make_config(tmp_path, finnhub_api_key="")
        cache = SQLiteTTLCache(cfg.cache_db)
        provider = FinnhubProvider(config=cfg, cache=cache)
        news = await provider.get_news("AAPL")
        bundle = await provider.get_company_bundle("AAPL")
        assert news["enabled"] is False
        assert news["items"] == []
        assert any("FINNHUB_API_KEY" in w for w in news["warnings"])

        assert bundle["enabled"] is False
        assert bundle["news"] == []
        assert bundle["insider_transactions"] == []
        assert bundle["eps_surprises"] == []
        assert bundle["recommendations"] == []
        assert any("FINNHUB_API_KEY" in w for w in bundle["warnings"])
        cache.close()

    asyncio.run(_run_disabled())

    # Enabled + mocked responses
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/company-news"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 101,
                        "headline": "Apple launches next-gen silicon",
                        "summary": "New chips announced.",
                        "source": "Reuters",
                        "url": "https://example.local/101",
                        "datetime": 1766500000,
                    }
                ],
            )
        if path.endswith("/stock/insider-transactions"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "name": "Tim Cook",
                            "share": 100000,
                            "change": -5000,
                            "filingDate": "2026-11-01",
                            "transactionDate": "2026-10-30",
                            "transactionCode": "S",
                            "transactionPrice": 225.0,
                        }
                    ]
                },
            )
        if path.endswith("/stock/earnings"):
            return httpx.Response(
                200,
                json=[
                    {
                        "period": "2026-09-30",
                        "quarter": 4,
                        "year": 2026,
                        "actual": 1.64,
                        "estimate": 1.60,
                        "surprise": 0.04,
                        "surprisePercent": 2.5,
                    }
                ],
            )
        if path.endswith("/stock/recommendation"):
            return httpx.Response(
                200,
                json=[
                    {
                        "period": "2026-12-01",
                        "strongBuy": 18,
                        "buy": 15,
                        "hold": 8,
                        "sell": 2,
                        "strongSell": 0,
                    }
                ],
            )
        return httpx.Response(404, json={})

    async def _run_enabled():
        cfg = _make_config(tmp_path, finnhub_api_key="test-finnhub-key")
        cache = SQLiteTTLCache(cfg.cache_db)
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = FinnhubProvider(config=cfg, cache=cache, client=client)
            bundle = await provider.get_company_bundle("AAPL", news_limit=5)
            assert bundle["enabled"] is True
            assert len(bundle["news"]) == 1
            assert bundle["news"][0].headline == "Apple launches next-gen silicon"
            assert len(bundle["insider_transactions"]) == 1
            assert len(bundle["eps_surprises"]) == 1
            assert bundle["eps_surprises"][0]["actual"] == 1.64
            assert len(bundle["recommendations"]) == 1
            assert bundle["recommendations"][0]["strong_buy"] == 18
        cache.close()

    asyncio.run(_run_enabled())


def test_edgar_provider_mocked_parsing_and_sqlite_caching(tmp_path, monkeypatch):
    company_calls = []

    class FakeTenKObj:
        risk_factors = "Item 1A Risk Factors: Supply chain concentration and regulatory risks."
        management_discussion = "Item 7 MD&A: Services revenue expanded strongly year-over-year."

    class FakeFiling:
        def __init__(self, form, acc, fdate, desc):
            self.form = form
            self.accession_number = acc
            self.filing_date = fdate
            self.primary_doc_description = desc
            self.filing_url = f"https://www.sec.gov/Archives/{acc}"

        def obj(self):
            return FakeTenKObj()

    class FakeCompany:
        def __init__(self, ticker):
            company_calls.append(ticker)
            self.cik = "0000320193"
            self.name = "Apple Inc."
            self.not_found = False

        def income_statement(self, periods=4, period="annual", as_dataframe=True):
            return pd.DataFrame(
                [
                    {"label": "Total Revenue", "concept": "us-gaap_Revenues", "2024": 391000, "2025": 430100},
                    {"label": "Gross Profit", "concept": "us-gaap_GrossProfit", "2024": 180000, "2025": 202147},
                    {"label": "Operating Income", "concept": "us-gaap_OperatingIncomeLoss", "2024": 123000, "2025": 137632},
                    {"label": "Net Income", "concept": "us-gaap_NetIncomeLoss", "2024": 93700, "2025": 107525},
                ]
            )

        def balance_sheet(self, periods=4, period="annual", as_dataframe=True):
            return pd.DataFrame(
                [{"label": "Total Assets", "concept": "us-gaap_Assets", "2024": 364980, "2025": 380000}]
            )

        def cash_flow_statement(self, periods=4, period="annual", as_dataframe=True):
            return pd.DataFrame(
                [{"label": "Operating Cash Flow", "concept": "us-gaap_NetCashProvidedByUsedInOperatingActivities", "2024": 118000, "2025": 126000}]
            )

        def get_filings(self, form=None):
            return [
                FakeFiling("10-K", "0000320193-25-000079", "2025-11-01", "Annual Report"),
                FakeFiling("8-K", "0000320193-25-000080", "2025-12-01", "Current Report"),
            ]

    monkeypatch.setattr(edgar_mod, "Company", FakeCompany)
    monkeypatch.setattr(edgar_mod, "set_identity", lambda ident: None)

    async def _run():
        cfg = _make_config(tmp_path)
        cache = SQLiteTTLCache(cfg.cache_db)
        provider = EdgarProvider(
            config=cfg,
            cache=cache,
            rate_limiter=AsyncTokenBucket(6000, 50),
        )

        fin = await provider.get_financials("AAPL")
        assert fin["symbol"] == "AAPL"
        assert fin["company_name"] == "Apple Inc."
        assert len(fin["statements"]["income"]["rows"]) == 4
        assert fin["margins"]["2025"]["operating_margin_pct"] == 32.0
        assert fin["yoy_growth"]["2025"]["revenue_yoy_pct"] == 10.0

        # Second call served strictly from SQLiteTTLCache
        fin2 = await provider.get_financials("AAPL")
        assert fin2["margins"]["2025"]["net_margin_pct"] == 25.0

        filings = await provider.get_filings("AAPL", limit=5)
        assert len(filings["filings"]) == 2
        ten_k = filings["filings"][0]
        assert ten_k["form"] == "10-K"
        assert "Supply chain concentration" in ten_k["item_1a"]
        assert "Services revenue expanded" in ten_k["item_7"]

        # Second filings call served from SQLite cache
        filings2 = await provider.get_filings("AAPL", limit=5)
        assert len(filings2["filings"]) == 2

        # Crypto gracefully returns empty with warning
        crypto_fin = await provider.get_financials("BTC/USD")
        assert crypto_fin["statements"]["income"]["rows"] == []
        assert len(crypto_fin["warnings"]) == 1
        cache.close()

    asyncio.run(_run())
    # Only 2 Company instantiations total: 1 for financials + 1 for filings (cached repeats skipped)
    assert len(company_calls) == 2


def test_fred_provider_parquet_and_optional_api_mock(tmp_path):
    # 1. Test against real data/lake/macro_daily.parquet with no FRED_API_KEY
    async def _run_local_parquet():
        cfg = _make_config(tmp_path, fred_api_key="")
        cache = SQLiteTTLCache(cfg.cache_db)
        provider = FredProvider(config=cfg, cache=cache)
        snap = await provider.get_macro_snapshot(days=30)
        assert snap.as_of != ""
        assert len(snap.history) > 0
        assert snap.dgs3mo is not None
        assert snap.vix is not None
        assert snap.t10y2y is not None
        assert any("FRED_API_KEY" in w for w in snap.warnings)
        cache.close()

    asyncio.run(_run_local_parquet())

    # 2. Test with temp parquet + mocked FRED API enrichment + caching
    temp_parquet = tmp_path / "macro_daily.parquet"
    pd.DataFrame(
        [
            {"date": pd.Timestamp("2026-12-22"), "DGS3MO": 4.45, "VIXCLS": 17.35, "T10Y2Y": 0.17},
            {"date": pd.Timestamp("2026-12-23"), "DGS3MO": 4.42, "VIXCLS": 15.68, "T10Y2Y": 0.19},
        ]
    ).to_parquet(temp_parquet, index=False)

    mock_rates = {
        "DGS1MO": "4.35",
        "DGS3MO": "4.40",
        "DGS6MO": "4.32",
        "DGS1": "4.20",
        "DGS2": "4.15",
        "DGS5": "4.25",
        "DGS10": "4.45",
        "DGS20": "4.70",
        "DGS30": "4.65",
        "FEDFUNDS": "4.33",
    }
    fred_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        sid = request.url.params.get("series_id", "")
        fred_calls.append(sid)
        val = mock_rates.get(sid, ".")
        return httpx.Response(
            200,
            json={"observations": [{"date": "2026-12-24", "value": val}]},
        )

    async def _run_api_enriched():
        cfg = _make_config(tmp_path, fred_api_key="test-fred-key")
        cache = SQLiteTTLCache(cfg.cache_db)
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = FredProvider(
                config=cfg,
                cache=cache,
                parquet_path=temp_parquet,
                client=client,
            )
            snap = await provider.get_macro_snapshot(days=10)
            assert snap.as_of == "2026-12-24"
            assert len(snap.yield_curve) == 9
            assert snap.dgs3mo == 4.4
            assert snap.fed_funds == 4.33
            assert snap.t10y2y == 0.3  # 4.45 - 4.15
            assert snap.vix == 15.68
            assert snap.warnings == []

            # Second call hits SQLite cache for all 10 FRED series (no extra HTTP calls)
            snap2 = await provider.get_macro_snapshot(days=10)
            assert len(snap2.yield_curve) == 9
        cache.close()

    asyncio.run(_run_api_enriched())
    assert len(fred_calls) == 10


def test_alpaca_provider_equity_adjustment_all_and_crypto_clean(tmp_path):
    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.url.path, dict(request.url.params)))
        if request.url.path == "/v2/stocks/NVDA/bars":
            return httpx.Response(
                200,
                json={
                    "bars": [
                        {
                            "t": "2026-12-23T14:30:00Z",
                            "o": 138.0,
                            "h": 141.0,
                            "l": 137.5,
                            "c": 140.2,
                            "v": 2500000,
                        }
                    ]
                },
            )
        if request.url.path == "/v1beta3/crypto/us/bars":
            return httpx.Response(
                200,
                json={
                    "bars": {
                        "ETH/USD": [
                            {
                                "t": "2026-12-23T00:00:00Z",
                                "o": 3400.0,
                                "h": 3450.0,
                                "l": 3380.0,
                                "c": 3425.0,
                                "v": 42.0,
                            }
                        ]
                    }
                },
            )
        return httpx.Response(404, json={})

    async def _run():
        cfg = _make_config(tmp_path)
        cache = SQLiteTTLCache(cfg.cache_db)
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = AlpacaMarketProvider(config=cfg, cache=cache, client=client)
            eq = await provider.get_bars("NVDA", timeframe="1D", limit=5)
            cr = await provider.get_bars("ETH/USD", timeframe="1h", limit=5)
            assert len(eq["bars"]) == 1
            assert len(cr["bars"]) == 1
        cache.close()

    asyncio.run(_run())
    assert len(captured) == 2
    eq_path, eq_params = captured[0]
    cr_path, cr_params = captured[1]
    assert eq_path == "/v2/stocks/NVDA/bars"
    assert eq_params.get("adjustment") == "all"
    assert cr_path == "/v1beta3/crypto/us/bars"
    assert "adjustment" not in cr_params


def test_alpaca_provider_next_page_token_stitching_and_page_guards(tmp_path):
    # 1. Multi-page bar stitching (3 pages) + caching
    pages = {
        None: {
            "bars": [
                {"t": "2026-12-19T14:30:00Z", "o": 100.0, "h": 102.0, "l": 99.0, "c": 101.0, "v": 100},
                {"t": "2026-12-20T14:30:00Z", "o": 101.0, "h": 103.0, "l": 100.0, "c": 102.0, "v": 110},
            ],
            "next_page_token": "tok-page-2",
        },
        "tok-page-2": {
            "bars": [
                {"t": "2026-12-21T14:30:00Z", "o": 102.0, "h": 104.0, "l": 101.0, "c": 103.0, "v": 120},
                {"t": "2026-12-22T14:30:00Z", "o": 103.0, "h": 105.0, "l": 102.0, "c": 104.0, "v": 130},
            ],
            "next_page_token": "tok-page-3",
        },
        "tok-page-3": {
            "bars": [
                {"t": "2026-12-23T14:30:00Z", "o": 104.0, "h": 106.0, "l": 103.0, "c": 105.0, "v": 140},
            ],
            "next_page_token": None,
        },
    }
    page_requests = []

    def paged_handler(request: httpx.Request) -> httpx.Response:
        tok = request.url.params.get("page_token")
        page_requests.append((tok, request.url.params.get("limit"), request.url.params.get("adjustment")))
        return httpx.Response(200, json=pages[tok])

    async def _run_paged():
        cfg = _make_config(tmp_path)
        cache = SQLiteTTLCache(cfg.cache_db)
        async with httpx.AsyncClient(transport=httpx.MockTransport(paged_handler)) as client:
            provider = AlpacaMarketProvider(config=cfg, cache=cache, client=client)
            res = await provider.get_bars("AAPL", timeframe="1D", limit=10)
            assert len(res["bars"]) == 5
            assert [b.close for b in res["bars"]] == [101.0, 102.0, 103.0, 104.0, 105.0]
            assert all(res["bars"][i].time < res["bars"][i + 1].time for i in range(4))

            # Cached second call performs zero additional HTTP requests
            res2 = await provider.get_bars("AAPL", timeframe="1D", limit=10)
            assert len(res2["bars"]) == 5
        cache.close()

    asyncio.run(_run_paged())
    assert page_requests == [
        (None, "10", "all"),
        ("tok-page-2", "8", "all"),
        ("tok-page-3", "6", "all"),
    ]

    # 2. Repeated-token guard and max_pages=20 safety bound
    loop_calls = []

    def repeat_token_handler(request: httpx.Request) -> httpx.Response:
        loop_calls.append(request.url.params.get("page_token"))
        return httpx.Response(
            200,
            json={
                "bars": [
                    {"t": "2026-12-23T14:30:00Z", "o": 50.0, "h": 51.0, "l": 49.0, "c": 50.5, "v": 10}
                ],
                "next_page_token": "stuck-token",
            },
        )

    max_page_calls = []

    def endless_token_handler(request: httpx.Request) -> httpx.Response:
        idx = len(max_page_calls)
        max_page_calls.append(request.url.params.get("page_token"))
        return httpx.Response(
            200,
            json={
                "bars": [
                    {
                        "t": f"2026-12-{(idx % 28) + 1:02d}T14:30:00Z",
                        "o": 100.0 + idx,
                        "h": 101.0 + idx,
                        "l": 99.0 + idx,
                        "c": 100.5 + idx,
                        "v": 100,
                    }
                ],
                "next_page_token": f"tok-{idx + 1}",
            },
        )

    async def _run_guards():
        cfg = _make_config(tmp_path)
        cache = SQLiteTTLCache(cfg.cache_db)
        async with httpx.AsyncClient(transport=httpx.MockTransport(repeat_token_handler)) as c1:
            p1 = AlpacaMarketProvider(config=cfg, cache=cache, client=c1)
            r1 = await p1.get_bars("MSFT", timeframe="1D", limit=50)
            assert len(r1["bars"]) == 2  # initial page + 1 repeat before breaking
        async with httpx.AsyncClient(transport=httpx.MockTransport(endless_token_handler)) as c2:
            p2 = AlpacaMarketProvider(config=cfg, cache=cache, client=c2)
            r2 = await p2.get_bars("META", timeframe="1D", limit=500)
            assert len(r2["bars"]) == 20
        cache.close()

    asyncio.run(_run_guards())
    assert len(loop_calls) == 2
    assert len(max_page_calls) == 20


def test_alpaca_timeframes_extended_ranges_and_aliases(tmp_path):
    assert normalize_timeframe("1m") == "1m"
    assert normalize_timeframe("1M") == "1M"
    assert normalize_timeframe("1w") == "1W"
    assert normalize_timeframe("1week") == "1W"
    assert normalize_timeframe("3mo") == "3M"
    assert normalize_timeframe("6mo") == "6M"
    assert normalize_timeframe("all") == "ALL"
    assert ALPACA_TIMEFRAMES["1W"] == "1Week"
    assert ALPACA_TIMEFRAMES["ALL"] == "1Month"
    assert ALPACA_TIMEFRAMES["3M"] == "1Day"

    captured_tfs = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_tfs.append((request.url.params.get("timeframe"), request.url.params.get("start")))
        return httpx.Response(
            200,
            json={
                "bars": [
                    {
                        "t": "2026-12-23T00:00:00Z",
                        "o": 130.0,
                        "h": 136.0,
                        "l": 129.0,
                        "c": 135.0,
                        "v": 500000,
                    }
                ]
            },
        )

    async def _run():
        cfg = _make_config(tmp_path)
        cache = SQLiteTTLCache(cfg.cache_db)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = AlpacaMarketProvider(config=cfg, cache=cache, client=client)
            for tf in ("1W", "1M", "3M", "6M", "ALL"):
                res = await provider.get_bars("NVDA", timeframe=tf, limit=100)
                assert res["timeframe"] == tf
                assert len(res["bars"]) == 1
        cache.close()

    asyncio.run(_run())
    assert [tf for tf, _ in captured_tfs] == ["1Week", "1Day", "1Day", "1Day", "1Month"]


def test_edgar_fast_filings_metadata_on_demand_items_and_fa_meta_filter(tmp_path, monkeypatch):
    obj_calls = []

    class FakeTenKObj:
        risk_factors = "Item 1A Risk Factors: Fab capacity concentration."
        management_discussion = "Item 7 MD&A: Data center revenue surged."

    class FakeEntityFiling:
        def __init__(self, form, acc, fdate, desc, primary_doc):
            self.form = form
            self.accession_number = acc
            self.filing_date = fdate
            self.primary_doc_description = desc
            self.primary_document = primary_doc
            self.base_dir = f"https://www.sec.gov/Archives/edgar/data/1045810/{acc.replace('-', '')}"

        @property
        def filing_url(self):
            raise AssertionError("filing_url should not be accessed when primary_document + base_dir exist")

        def obj(self):
            obj_calls.append(self.accession_number)
            return FakeTenKObj()

    class FakeCompany:
        def __init__(self, ticker):
            self.cik = "0001045810"
            self.name = "NVIDIA CORP"
            self.not_found = False

        def income_statement(self, periods=4, period="annual", as_dataframe=True):
            return pd.DataFrame(
                [
                    {
                        "label": "Total Revenue",
                        "concept": "us-gaap_Revenues",
                        "depth": 1,
                        "is_abstract": False,
                        "is_total": True,
                        "section": "Income",
                        "confidence": 1.0,
                        "FY 2025": 130497000000,
                        "FY 2026": 200000000000,
                    }
                ]
            )

        def balance_sheet(self, periods=4, period="annual", as_dataframe=True):
            return pd.DataFrame()

        def cash_flow_statement(self, periods=4, period="annual", as_dataframe=True):
            return pd.DataFrame()

        def get_filings(self, form=None, accession_number=None, trigger_full_load=True):
            all_rows = [
                FakeEntityFiling("10-K", "0001045810-26-000010", "2026-02-25", "10-K", "nvda-20260125.htm"),
                FakeEntityFiling("8-K", "0001045810-26-000015", "2026-03-01", "8-K", "nvda-8k.htm"),
            ]
            if accession_number:
                return [r for r in all_rows if r.accession_number == accession_number]
            return all_rows

    monkeypatch.setattr(edgar_mod, "Company", FakeCompany)
    monkeypatch.setattr(edgar_mod, "set_identity", lambda ident: None)

    async def _run():
        cfg = _make_config(tmp_path)
        cache = SQLiteTTLCache(cfg.cache_db)
        provider = EdgarProvider(config=cfg, cache=cache, rate_limiter=AsyncTokenBucket(6000, 50))

        # Verify internal XBRL metadata columns are stripped from FA columns
        fin = await provider.get_financials("NVDA")
        cols = fin["statements"]["income"]["columns"]
        assert cols == ["FY 2025", "FY 2026"]

        # Fast metadata listing skips .obj() and builds direct SEC URL from base_dir + primary_document
        fast = await provider.get_filings("NVDA", limit=5, extract_items=False)
        assert len(fast["filings"]) == 2
        assert fast["filings"][0]["item_1a"] is None
        assert fast["filings"][0]["item_7"] is None
        assert fast["filings"][0]["url"].endswith("/nvda-20260125.htm")
        assert obj_calls == []

        # On-demand item extraction fetches single filing and caches in SQLite
        items = await provider.get_filing_items("NVDA", "0001045810-26-000010")
        assert "Fab capacity concentration" in items["item_1a"]
        assert "Data center revenue surged" in items["item_7"]
        items_cached = await provider.get_filing_items("NVDA", "0001045810-26-000010")
        assert items_cached["item_1a"] == items["item_1a"]
        cache.close()

    asyncio.run(_run())
    assert obj_calls == ["0001045810-26-000010"]


def test_multi_source_news_provider_google_and_yahoo_rss(tmp_path):
    google_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>NVIDIA expands AI cluster footprint - Reuters</title>
        <link>https://news.google.com/articles/nvda-1</link>
        <pubDate>Wed, 23 Dec 2026 19:00:00 GMT</pubDate>
        <source url="https://reuters.com">Reuters</source>
        <description>&lt;p&gt;New GPU deployments announced.&lt;/p&gt;</description>
      </item>
    </channel></rss>"""

    yahoo_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>NVDA supply outlook strengthens for Q4</title>
        <link>https://finance.yahoo.com/news/nvda-q4.html</link>
        <pubDate>Wed, 23 Dec 2026 18:00:00 GMT</pubDate>
        <description>Analysts cite strong Blackwell ramp.</description>
      </item>
    </channel></rss>"""

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "news.google.com" in str(request.url):
            return httpx.Response(200, text=google_xml)
        if "feeds.finance.yahoo.com" in str(request.url):
            return httpx.Response(200, text=yahoo_xml)
        return httpx.Response(404, text="")

    async def _run():
        cfg = _make_config(tmp_path)
        cache = SQLiteTTLCache(cfg.cache_db)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            prov = MultiSourceNewsProvider(config=cfg, cache=cache, client=client)
            res = await prov.get_rss_news("NVDA", limit=10)
            assert res["symbol"] == "NVDA"
            assert set(res["sources_used"]) == {"Google News", "Yahoo Finance"}
            assert len(res["items"]) == 2
            g_item = next(it for it in res["items"] if it["provider"] == "Google News")
            assert g_item["headline"] == "NVIDIA expands AI cluster footprint"
            assert g_item["source"] == "Google News (Reuters)"
            assert g_item["published_at"] == "2026-12-23T19:00:00Z"

            # Second call served strictly from SQLite cache
            res2 = await prov.get_rss_news("NVDA", limit=10)
            assert len(res2["items"]) == 2
        cache.close()

    asyncio.run(_run())
    assert len(calls) == 2


def test_massive_provider_bars_volumes_news_dividends_and_403(tmp_path: Path):
    """MassiveProvider fetches consolidated bars, volumes, news, and dividends with SQLite caching."""
    from terminal.providers.massive_feed import MassiveProvider

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.headers.get("authorization") == "Bearer massive-test-key"
        if "/v2/aggs/ticker/AAPL/range/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "results": [
                        {"t": 1798520400000, "o": 344.0, "h": 345.0, "l": 341.0, "c": 343.76, "v": 22997829.0}
                    ],
                },
            )
        if "/v2/reference/news" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "results": [
                        {
                            "id": "m-1",
                            "title": "Apple consolidated volume headline",
                            "description": "Strong close.",
                            "article_url": "https://example.local/m-1",
                            "published_utc": "2026-12-29T20:00:00Z",
                            "tickers": ["AAPL"],
                            "publisher": {"name": "GlobeNewswire"},
                        }
                    ],
                },
            )
        if "/v3/reference/dividends" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "results": [{"ticker": "AAPL", "ex_dividend_date": "2026-11-12", "cash_amount": 0.27}],
                },
            )
        if "/v2/aggs/ticker/FORBIDDEN/" in request.url.path:
            return httpx.Response(403, json={"status": "NOT_AUTHORIZED"})
        return httpx.Response(404, json={})

    async def _run():
        cfg = _make_config(tmp_path)
        cfg.massive_api_key = "massive-test-key"
        cache = SQLiteTTLCache(cfg.cache_db)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            prov = MassiveProvider(config=cfg, cache=cache, client=client)
            bars_res = await prov.get_bars("AAPL", timeframe="1D", limit=50)
            assert bars_res["source"] == "massive"
            assert len(bars_res["bars"]) == 1
            assert bars_res["bars"][0].close == 343.76
            assert bars_res["bars"][0].volume == 22997829.0

            vols = await prov.get_consolidated_volumes("AAPL", timeframe="1D", limit=50)
            assert vols["2026-12-29"] == 22997829.0  # served from cached bars

            news_res = await prov.get_news("AAPL", limit=5)
            assert len(news_res["items"]) == 1
            assert news_res["items"][0].source == "Massive (GlobeNewswire)"

            div_res = await prov.get_dividends("AAPL", limit=4)
            assert div_res["enabled"] is True
            assert div_res["dividends"][0]["cash_amount"] == 0.27

            denied = await prov.get_bars("FORBIDDEN", timeframe="1D", limit=10)
            assert denied["bars"] == []
            assert denied["warnings"]
        cache.close()

    asyncio.run(_run())
    assert len(calls) == 4  # 1 aggs, 1 news, 1 dividends, 1 forbidden (volumes hit cache)

