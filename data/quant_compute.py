"""
data/quant_compute.py - Deterministic Fundamental Cross-Check Module
Rule: Python computes math; LLMs reason.
Computes all price performance, 52-week range positioning, valuation multiples,
growth, profitability, leverage, and return metrics deterministically from yfinance
into a strictly typed Pydantic v2 FundamentalSnapshot model.
"""

from __future__ import annotations

import datetime
from typing import List, Optional

import pandas as pd
import yfinance as yf
from pydantic import BaseModel, Field


class FundamentalSnapshot(BaseModel):
    """Typed deterministic financial snapshot with graceful None handling."""

    ticker: str
    company_name: str
    sector: Optional[str] = None
    industry: Optional[str] = None
    currency: str = "USD"
    computed_at: str = Field(
        default_factory=lambda: datetime.datetime.now(datetime.timezone.utc).isoformat()
    )

    # Price & Momentum
    current_price: Optional[float] = None
    return_1m_pct: Optional[float] = None
    return_3m_pct: Optional[float] = None
    return_1y_pct: Optional[float] = None
    high_52w: Optional[float] = None
    low_52w: Optional[float] = None
    pct_from_52w_high: Optional[float] = None
    pct_from_52w_low: Optional[float] = None
    range_52w_position_pct: Optional[float] = None  # 0% = 52w low, 100% = 52w high

    # Valuation Multiples
    market_cap: Optional[float] = None
    market_cap_fmt: Optional[str] = None
    forward_pe: Optional[float] = None
    trailing_pe: Optional[float] = None
    ev_to_ebitda: Optional[float] = None
    price_to_sales: Optional[float] = None

    # Operating & Capital Quality
    yoy_revenue_growth_pct: Optional[float] = None
    operating_margin_pct: Optional[float] = None
    fcf_margin_pct: Optional[float] = None
    debt_to_equity: Optional[float] = None
    roe_pct: Optional[float] = None

    data_quality_notes: List[str] = Field(default_factory=list)


def _safe_float(val: object) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        if pd.isna(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _round_opt(val: Optional[float], digits: int = 2) -> Optional[float]:
    return round(val, digits) if val is not None else None


def _format_market_cap(mcap: Optional[float]) -> Optional[str]:
    if mcap is None or mcap <= 0:
        return None
    k = 1000.0
    m = k * k
    b = m * k
    t = b * k
    if mcap >= t:
        return f"${mcap / t:.2f}T"
    if mcap >= b:
        return f"${mcap / b:.2f}B"
    if mcap >= m:
        return f"${mcap / m:.2f}M"
    return f"${mcap:,.0f}"


def _compute_trailing_return(closes: pd.Series, trading_days: int) -> Optional[float]:
    if closes.empty or len(closes) < 2:
        return None
    end_px = _safe_float(closes.iloc[-1])
    if end_px is None or end_px <= 0:
        return None
    if len(closes) <= trading_days:
        start_px = _safe_float(closes.iloc[0])
    else:
        start_px = _safe_float(closes.iloc[-(trading_days + 1)])
    if start_px is None or start_px <= 0:
        return None
    return round(((end_px - start_px) / start_px) * 100.0, 2)


def compute_fundamental_snapshot(ticker: str) -> FundamentalSnapshot:
    """
    Deterministically compute valuation, growth, margin, leverage, and return
    metrics via yfinance without delegating any arithmetic to an LLM.
    """
    sym = (ticker or "NVDA").strip().upper()
    notes: List[str] = []

    t = yf.Ticker(sym)
    try:
        info = t.info or {}
    except Exception as exc:
        info = {}
        notes.append(f"yfinance .info partial/unavailable: {exc}")

    try:
        fi = t.fast_info
    except Exception:
        fi = None

    try:
        hist = t.history(period="1y")
    except Exception as exc:
        hist = pd.DataFrame()
        notes.append(f"1Y price history unavailable: {exc}")

    closes = hist["Close"].dropna() if (not hist.empty and "Close" in hist.columns) else pd.Series(dtype=float)

    current_price = (
        _safe_float(getattr(fi, "last_price", None))
        or _safe_float(info.get("currentPrice"))
        or _safe_float(info.get("regularMarketPrice"))
        or (_safe_float(closes.iloc[-1]) if not closes.empty else None)
    )

    ret_1m = _compute_trailing_return(closes, 21)
    ret_3m = _compute_trailing_return(closes, 63)
    ret_1y = _compute_trailing_return(closes, min(252, max(1, len(closes) - 1))) if len(closes) >= 2 else None

    high_52w = (
        _safe_float(getattr(fi, "year_high", None))
        or _safe_float(info.get("fiftyTwoWeekHigh"))
        or (_safe_float(hist["High"].max()) if (not hist.empty and "High" in hist.columns) else None)
    )
    low_52w = (
        _safe_float(getattr(fi, "year_low", None))
        or _safe_float(info.get("fiftyTwoWeekLow"))
        or (_safe_float(hist["Low"].min()) if (not hist.empty and "Low" in hist.columns) else None)
    )

    pct_from_high = None
    pct_from_low = None
    range_pos = None
    if current_price and high_52w and high_52w > 0:
        pct_from_high = round(((current_price - high_52w) / high_52w) * 100.0, 2)
    if current_price and low_52w and low_52w > 0:
        pct_from_low = round(((current_price - low_52w) / low_52w) * 100.0, 2)
    if current_price and high_52w and low_52w and high_52w > low_52w:
        range_pos = round(max(0.0, min(100.0, ((current_price - low_52w) / (high_52w - low_52w)) * 100.0)), 1)

    market_cap = _safe_float(getattr(fi, "market_cap", None)) or _safe_float(info.get("marketCap"))
    forward_pe = _safe_float(info.get("forwardPE"))
    trailing_pe = _safe_float(info.get("trailingPE"))
    ev_ebitda = _safe_float(info.get("enterpriseToEbitda"))
    p_sales = _safe_float(info.get("priceToSalesTrailing12Months"))

    rev_growth_raw = _safe_float(info.get("revenueGrowth"))
    yoy_rev_growth = round(rev_growth_raw * 100.0, 2) if rev_growth_raw is not None else None

    op_margin_raw = _safe_float(info.get("operatingMargins"))
    op_margin = round(op_margin_raw * 100.0, 2) if op_margin_raw is not None else None

    fcf_raw = _safe_float(info.get("freeCashflow"))
    tot_rev_raw = _safe_float(info.get("totalRevenue"))
    fcf_margin = None
    if fcf_raw is not None and tot_rev_raw is not None and tot_rev_raw > 0:
        fcf_margin = round((fcf_raw / tot_rev_raw) * 100.0, 2)

    # yfinance reports debtToEquity in % points (e.g. 15.2 means 0.152 or 15.2%) -> preserve ratio as reported or normalized
    dte_raw = _safe_float(info.get("debtToEquity"))
    # Convert Yahoo's percentage debtToEquity (> 5.0 typically %) only if needed? Wait: keep transparent ratio note:
    # Actually Yahoo Finance returns debtToEquity in percentage (e.g. 41.2 = 0.41x). Let's normalize if > 5 or expose cleanly:
    debt_to_equity = round(dte_raw / 100.0, 2) if dte_raw is not None else None

    roe_raw = _safe_float(info.get("returnOnEquity"))
    roe_pct = round(roe_raw * 100.0, 2) if roe_raw is not None else None

    company_name = str(info.get("longName") or info.get("shortName") or sym)
    currency = str(getattr(fi, "currency", None) or info.get("currency") or "USD")

    if current_price is None:
        notes.append("Live current price missing from yfinance.")

    return FundamentalSnapshot(
        ticker=sym,
        company_name=company_name,
        sector=info.get("sector"),
        industry=info.get("industry"),
        currency=currency,
        current_price=_round_opt(current_price, 2),
        return_1m_pct=ret_1m,
        return_3m_pct=ret_3m,
        return_1y_pct=ret_1y,
        high_52w=_round_opt(high_52w, 2),
        low_52w=_round_opt(low_52w, 2),
        pct_from_52w_high=pct_from_high,
        pct_from_52w_low=pct_from_low,
        range_52w_position_pct=range_pos,
        market_cap=market_cap,
        market_cap_fmt=_format_market_cap(market_cap),
        forward_pe=_round_opt(forward_pe, 2),
        trailing_pe=_round_opt(trailing_pe, 2),
        ev_to_ebitda=_round_opt(ev_ebitda, 2),
        price_to_sales=_round_opt(p_sales, 2),
        yoy_revenue_growth_pct=yoy_rev_growth,
        operating_margin_pct=op_margin,
        fcf_margin_pct=fcf_margin,
        debt_to_equity=debt_to_equity,
        roe_pct=roe_pct,
        data_quality_notes=notes,
    )
