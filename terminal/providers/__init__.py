"""Provider schemas, ABCs, and concrete data connectors for Meridian Terminal."""

from __future__ import annotations

from terminal.providers.alpaca_feed import (
    ALPACA_TIMEFRAMES,
    AlpacaMarketProvider,
    AlpacaStreamClient,
    is_crypto_symbol,
    normalize_symbol,
    normalize_timeframe,
)
from terminal.providers.base import (
    FilingSummary,
    FinancialStatement,
    FundamentalsProvider,
    MacroSnapshot,
    MarketDataProvider,
    NewsItem,
    NewsProvider,
    OHLCVBar,
    ResearchSignal,
    TickEvent,
)
from terminal.providers.edgar_provider import EdgarProvider
from terminal.providers.finnhub_feed import FinnhubProvider
from terminal.providers.fred_provider import FredProvider

__all__ = [
    "ALPACA_TIMEFRAMES",
    "AlpacaMarketProvider",
    "AlpacaStreamClient",
    "EdgarProvider",
    "FilingSummary",
    "FinancialStatement",
    "FinnhubProvider",
    "FredProvider",
    "FundamentalsProvider",
    "MacroSnapshot",
    "MarketDataProvider",
    "NewsItem",
    "NewsProvider",
    "OHLCVBar",
    "ResearchSignal",
    "TickEvent",
    "is_crypto_symbol",
    "normalize_symbol",
    "normalize_timeframe",
]
