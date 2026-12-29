"""Canonical Pydantic v2 schemas and abstract provider contracts."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class OHLCVBar(BaseModel):
    """Normalized OHLCV candlestick bar with Unix epoch seconds timestamp."""

    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    symbol: str = ""
    timeframe: str = "1D"


class TickEvent(BaseModel):
    """Normalized real-time trade or quote midpoint tick event."""

    symbol: str
    price: float
    size: float = 0.0
    timestamp: float
    asset_class: str = "equity"
    source: str = "alpaca"


class FinancialStatement(BaseModel):
    """Structured multi-period financial statement table."""

    symbol: str
    statement_type: str
    columns: List[str]
    rows: List[Dict[str, Any]]
    source: str = "edgartools"
    warnings: List[str] = Field(default_factory=list)


class FilingSummary(BaseModel):
    """SEC filing metadata and extracted narrative sections."""

    accession_no: str
    form: str
    filing_date: str
    description: str = ""
    url: str = ""
    item_1a: Optional[str] = None
    item_7: Optional[str] = None


class NewsItem(BaseModel):
    """Normalized market/company news headline."""

    id: str
    headline: str
    summary: str = ""
    source: str = ""
    url: str = ""
    published_at: str = ""
    symbols: List[str] = Field(default_factory=list)


class MacroSnapshot(BaseModel):
    """Macroeconomic and Treasury yield curve snapshot."""

    as_of: str
    yield_curve: List[Dict[str, Any]] = Field(default_factory=list)
    t10y2y: Optional[float] = None
    vix: Optional[float] = None
    dgs3mo: Optional[float] = None
    fed_funds: Optional[float] = None
    history: List[Dict[str, Any]] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


class ResearchSignal(BaseModel):
    """Point-in-Time DeepResearcher intelligence signal."""

    ticker: str
    conviction_score: float = Field(ge=-1.0, le=1.0)
    risk_veto: bool = False
    catalyst_window: str = ""
    bull_case: List[str] = Field(default_factory=list)
    bear_case: List[str] = Field(default_factory=list)
    sources: List[str] = Field(default_factory=list)
    model_version: str = ""
    as_of_utc: str = ""
    summary: str = ""
    ledger_hash: str = ""


class MarketDataProvider(ABC):
    """Abstract interface for historical OHLCV market data providers."""

    @abstractmethod
    async def get_bars(
        self,
        symbol: str,
        timeframe: str = "1D",
        limit: int = 300,
    ) -> Dict[str, Any]:
        """Return {'symbol', 'timeframe', 'bars': List[OHLCVBar], 'warnings': List[str], 'source': str}."""


class FundamentalsProvider(ABC):
    """Abstract interface for SEC filings and financial statements providers."""

    @abstractmethod
    async def get_financials(
        self,
        symbol: str,
        period: str = "annual",
        periods: int = 4,
    ) -> Dict[str, Any]:
        """Return structured statements, margins, growth metrics, and warnings."""

    @abstractmethod
    async def get_filings(
        self,
        symbol: str,
        forms: Optional[List[str]] = None,
        limit: int = 12,
    ) -> Dict[str, Any]:
        """Return structured FilingSummary entries and warnings."""


class NewsProvider(ABC):
    """Abstract interface for ticker-tagged news providers."""

    @abstractmethod
    async def get_news(
        self,
        symbol: str,
        limit: int = 20,
    ) -> Dict[str, Any]:
        """Return {'symbol', 'items': List[NewsItem], 'warnings': List[str], 'enabled': bool, 'source': str}."""
