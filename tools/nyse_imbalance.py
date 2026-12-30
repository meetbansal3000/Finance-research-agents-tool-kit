"""
tools/nyse_imbalance.py
NYSE Opening & Closing Auction Order Imbalance Tracker core engine.

Implements:
- Zero-fabrication Pydantic v2 models for NYSE Pillar / NOI auction imbalance snapshots
- Deterministic NYSE Rule 7.35P clearing-price matching engine with collar clamping
- NYSE auction phase clock (reusing `tools/market_calendar.py` holidays & early closes)
- Tolerant CSV/TSV/pipe and JSON row feed parser for NYSE Pillar / Massive / Databento aliases
- SQLite persistence store (`data/nyse_imbalance.db` by default)
- Strictly opt-in deterministic synthetic simulator (`is_synthetic=True`)
- Analytics & service facade (`NYSEImbalanceService`)
"""

from __future__ import annotations

import contextlib
import csv
import datetime
import io
import math
import random
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

from tools.market_calendar import (
    is_nyse_trading_day,
    next_nyse_trading_day,
    nyse_session_close_time,
)

# ---------------------------------------------------------------------------
# Constants & Universe
# ---------------------------------------------------------------------------

DEFAULT_DB_PATH: Path = Path(__file__).resolve().parent.parent / "data" / "nyse_imbalance.db"

AUCTION_TYPES: Tuple[str, ...] = ("OPEN", "CLOSE", "HALT", "IPO")
AUCTION_TYPE_ALIASES: Dict[str, str] = {
    "OPEN": "OPEN",
    "O": "OPEN",
    "M": "OPEN",
    "OPENING": "OPEN",
    "CLOSE": "CLOSE",
    "C": "CLOSE",
    "CLOSING": "CLOSE",
    "HALT": "HALT",
    "H": "HALT",
    "REOPEN": "HALT",
    "IPO": "IPO",
    "I": "IPO",
}

IMBALANCE_SIDES: Tuple[str, ...] = ("BUY", "SELL", "BALANCED")
IMBALANCE_SIDE_ALIASES: Dict[str, str] = {
    "B": "BUY",
    "BUY": "BUY",
    "BUY_SIDE": "BUY",
    "S": "SELL",
    "SELL": "SELL",
    "SELL_SIDE": "SELL",
    "": "BALANCED",
    "N": "BALANCED",
    "NONE": "BALANCED",
    "NEUTRAL": "BALANCED",
    "BALANCED": "BALANCED",
    "0": "BALANCED",
}

FREEZE_STATUSES: Tuple[str, ...] = ("OPEN", "FROZEN")
ORDER_TYPES: Tuple[str, ...] = ("MOC", "MOO", "LOC", "LOO", "LIMIT", "DQUOTE")
MARKET_ORDER_TYPES: frozenset[str] = frozenset({"MOC", "MOO"})

# Flagship NYSE-listed universe (strictly for opt-in synthetic simulator / sector lookup).
# Reference price baselines are NEVER emitted in live mode.
NYSE_DEFAULT_UNIVERSE: Dict[str, Dict[str, Any]] = {
    "JPM": {"sector": "Financials", "ref_price": 245.50},
    "BAC": {"sector": "Financials", "ref_price": 46.20},
    "GS": {"sector": "Financials", "ref_price": 578.00},
    "V": {"sector": "Financials", "ref_price": 318.40},
    "WMT": {"sector": "Consumer Staples", "ref_price": 92.80},
    "KO": {"sector": "Consumer Staples", "ref_price": 63.10},
    "PG": {"sector": "Consumer Staples", "ref_price": 171.25},
    "HD": {"sector": "Consumer Discretionary", "ref_price": 398.60},
    "DIS": {"sector": "Communication", "ref_price": 112.40},
    "XOM": {"sector": "Energy", "ref_price": 118.75},
    "CVX": {"sector": "Energy", "ref_price": 156.90},
    "UNH": {"sector": "Healthcare", "ref_price": 512.30},
    "LLY": {"sector": "Healthcare", "ref_price": 785.00},
    "MRK": {"sector": "Healthcare", "ref_price": 102.45},
    "ABBV": {"sector": "Healthcare", "ref_price": 179.80},
    "CAT": {"sector": "Industrials", "ref_price": 384.20},
    "BA": {"sector": "Industrials", "ref_price": 174.50},
    "GE": {"sector": "Industrials", "ref_price": 182.60},
    "IBM": {"sector": "Technology", "ref_price": 224.90},
    "ORCL": {"sector": "Technology", "ref_price": 172.30},
}

_HIGH_BETA_SYMBOLS: frozenset[str] = frozenset({"BA", "GS", "CAT", "DIS", "GE", "ORCL"})

# Canonical field alias lookup (keys are stripped lowercase alphanumerics).
_FIELD_ALIASES: Dict[str, str] = {
    "symbol": "symbol",
    "ticker": "symbol",
    "t": "symbol",
    "auctiontype": "auction_type",
    "a": "auction_type",
    "pairedshares": "paired_shares",
    "pairedqty": "paired_shares",
    "paired": "paired_shares",
    "totalimbalanceshares": "total_imbalance_shares",
    "totalimbalanceqty": "total_imbalance_shares",
    "imbalanceqty": "total_imbalance_shares",
    "imbalanceshares": "total_imbalance_shares",
    "imbalance": "total_imbalance_shares",
    "marketimbalanceshares": "market_imbalance_shares",
    "marketimbalanceqty": "market_imbalance_shares",
    "imbalanceside": "imbalance_side",
    "side": "imbalance_side",
    "referenceprice": "reference_price",
    "refprice": "reference_price",
    "indicativematchprice": "indicative_match_price",
    "clearingprice": "indicative_match_price",
    "indmatchprice": "indicative_match_price",
    "continuousbookclearingprice": "continuous_book_clearing_price",
    "closingonlyclearingprice": "closing_only_clearing_price",
    "lowercollar": "lower_collar",
    "uppercollar": "upper_collar",
    "timestamputc": "timestamp_utc",
    "timestamp": "timestamp_utc",
    "ts": "timestamp_utc",
    "venue": "venue",
    "exchange": "venue",
    "sector": "sector",
    "auctiontimeet": "auction_time_et",
    "secondstoauction": "seconds_to_auction",
    "freezestatus": "freeze_status",
    "datasource": "data_source",
}


def _get_et_tz() -> datetime.tzinfo:
    try:
        return ZoneInfo("America/New_York")
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return datetime.timezone(datetime.timedelta(hours=-5), name="EST")


def _normalize_auction_type(value: Any) -> str:
    raw = str(value or "CLOSE").strip().upper()
    if raw in AUCTION_TYPE_ALIASES:
        return AUCTION_TYPE_ALIASES[raw]
    raise ValueError(f"Unsupported auction_type {value!r}; expected one of {AUCTION_TYPES}")


def _normalize_imbalance_side(value: Any) -> str:
    raw = str("" if value is None else value).strip().upper()
    if raw in IMBALANCE_SIDE_ALIASES:
        return IMBALANCE_SIDE_ALIASES[raw]
    raise ValueError(f"Unsupported imbalance_side {value!r}; expected one of {IMBALANCE_SIDES}")


def _normalize_header(name: str) -> str:
    cleaned = name.lstrip("\ufeff").strip().lower()
    return re.sub(r"[^a-z0-9]", "", cleaned)


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_number(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    text = str(value).strip()
    if not text or text.upper() in {"N/A", "NA", "NULL", "NONE", "-"}:
        return None
    text = text.replace(",", "").replace("$", "").strip()
    num = float(text)
    if not math.isfinite(num):
        return None
    return num


def _parse_timestamp_utc(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        val = float(value)
        if val > 1e16:  # nanoseconds
            val /= 1e9
        elif val > 1e13:  # microseconds
            val /= 1e6
        elif val > 1e11:  # milliseconds
            val /= 1e3
        dt = datetime.datetime.fromtimestamp(val, tz=datetime.timezone.utc)
        return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return _parse_timestamp_utc(float(text))
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    else:
        dt = dt.astimezone(datetime.timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _format_et_from_utc_iso(ts_utc_iso: str) -> str:
    parsed = _parse_timestamp_utc(ts_utc_iso)
    if not parsed:
        return ""
    dt = datetime.datetime.fromisoformat(parsed.replace("Z", "+00:00"))
    return dt.astimezone(_get_et_tz()).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Pydantic v2 Models
# ---------------------------------------------------------------------------

class AuctionImbalanceSnapshot(BaseModel):
    """Single NYSE auction order imbalance snapshot with derived microstructure metrics."""

    symbol: str
    venue: str = "NYSE"
    auction_type: str = "CLOSE"
    sector: str = "Other"
    timestamp_utc: str
    timestamp_et: str = ""
    auction_time_et: str = "16:00:00"
    seconds_to_auction: int = 0
    freeze_status: str = "OPEN"
    imbalance_side: str = "BALANCED"
    total_imbalance_shares: int = Field(default=0, ge=0)
    market_imbalance_shares: int = Field(default=0, ge=0)
    paired_shares: int = Field(default=0, ge=0)
    reference_price: float = Field(gt=0)
    indicative_match_price: float = Field(gt=0)
    continuous_book_clearing_price: Optional[float] = Field(default=None, gt=0)
    closing_only_clearing_price: Optional[float] = Field(default=None, gt=0)
    lower_collar: Optional[float] = Field(default=None, gt=0)
    upper_collar: Optional[float] = Field(default=None, gt=0)
    data_source: str = "nyse_pillar_csv"
    is_synthetic: bool = False

    @field_validator("symbol", mode="before")
    @classmethod
    def _clean_symbol(cls, v: Any) -> str:
        sym = str(v or "").strip().upper()
        if not sym:
            raise ValueError("symbol must be non-empty")
        return sym

    @field_validator("venue", mode="before")
    @classmethod
    def _clean_venue(cls, v: Any) -> str:
        return str(v or "NYSE").strip().upper()

    @field_validator("auction_type", mode="before")
    @classmethod
    def _clean_auction_type(cls, v: Any) -> str:
        return _normalize_auction_type(v)

    @field_validator("imbalance_side", mode="before")
    @classmethod
    def _clean_side(cls, v: Any) -> str:
        return _normalize_imbalance_side(v)

    @field_validator("freeze_status", mode="before")
    @classmethod
    def _clean_freeze(cls, v: Any) -> str:
        val = str(v or "OPEN").strip().upper()
        if val not in FREEZE_STATUSES:
            raise ValueError(f"Unsupported freeze_status {v!r}; expected one of {FREEZE_STATUSES}")
        return val

    @model_validator(mode="after")
    def _fill_defaults(self) -> "AuctionImbalanceSnapshot":
        if not self.timestamp_et:
            try:
                self.timestamp_et = _format_et_from_utc_iso(self.timestamp_utc)
            except ValueError:
                self.timestamp_et = ""
        if self.sector == "Other" and self.symbol in NYSE_DEFAULT_UNIVERSE:
            self.sector = str(NYSE_DEFAULT_UNIVERSE[self.symbol]["sector"])
        return self

    @computed_field
    @property
    def signed_imbalance_shares(self) -> int:
        if self.imbalance_side == "BUY":
            return self.total_imbalance_shares
        if self.imbalance_side == "SELL":
            return -self.total_imbalance_shares
        return 0

    @computed_field
    @property
    def clearing_price(self) -> float:
        return self.indicative_match_price

    @computed_field
    @property
    def imbalance_notional(self) -> float:
        return self.signed_imbalance_shares * self.indicative_match_price

    @computed_field
    @property
    def abs_imbalance_notional(self) -> float:
        return abs(self.imbalance_notional)

    @computed_field
    @property
    def paired_notional(self) -> float:
        return self.paired_shares * self.indicative_match_price

    @computed_field
    @property
    def total_auction_shares(self) -> int:
        return self.paired_shares + self.total_imbalance_shares

    @computed_field
    @property
    def imbalance_ratio_pct(self) -> float:
        return (self.total_imbalance_shares / max(1, self.total_auction_shares)) * 100.0

    @computed_field
    @property
    def buy_shares_implied(self) -> int:
        return self.paired_shares + (self.total_imbalance_shares if self.imbalance_side == "BUY" else 0)

    @computed_field
    @property
    def sell_shares_implied(self) -> int:
        return self.paired_shares + (self.total_imbalance_shares if self.imbalance_side == "SELL" else 0)

    @computed_field
    @property
    def buy_pressure_pct(self) -> float:
        total = self.buy_shares_implied + self.sell_shares_implied
        return (self.buy_shares_implied / max(1, total)) * 100.0

    @computed_field
    @property
    def sell_pressure_pct(self) -> float:
        return 100.0 - self.buy_pressure_pct

    @computed_field
    @property
    def clearing_dislocation_bps(self) -> float:
        return ((self.indicative_match_price - self.reference_price) / self.reference_price) * 10000.0

    @computed_field
    @property
    def collar_utilization_pct(self) -> Optional[float]:
        if (
            self.lower_collar is not None
            and self.upper_collar is not None
            and self.lower_collar >= self.upper_collar
        ):
            return None
        if self.indicative_match_price >= self.reference_price:
            if self.upper_collar is None or self.upper_collar <= self.reference_price:
                return None
            return (
                (self.indicative_match_price - self.reference_price)
                / (self.upper_collar - self.reference_price)
            ) * 100.0
        if self.lower_collar is None or self.lower_collar >= self.reference_price:
            return None
        return (
            (self.reference_price - self.indicative_match_price)
            / (self.reference_price - self.lower_collar)
        ) * 100.0

    @computed_field
    @property
    def collar_breach_risk(self) -> bool:
        util = self.collar_utilization_pct
        return util is not None and util >= 85.0

    def to_enriched_dict(self) -> Dict[str, Any]:
        """Return full JSON-serializable snapshot dictionary including computed fields."""
        return self.model_dump()


class AuctionOrder(BaseModel):
    """Single auction order submitted to the NYSE Rule 7.35P matcher."""

    side: str
    order_type: str = "LOC"
    quantity: int = Field(gt=0)
    limit_price: Optional[float] = Field(default=None, gt=0)

    @field_validator("side", mode="before")
    @classmethod
    def _clean_side(cls, v: Any) -> str:
        val = str(v or "").strip().upper()
        if val in ("B", "BUY"):
            return "BUY"
        if val in ("S", "SELL"):
            return "SELL"
        raise ValueError(f"Order side must be BUY or SELL, got {v!r}")

    @field_validator("order_type", mode="before")
    @classmethod
    def _clean_order_type(cls, v: Any) -> str:
        val = str(v or "LOC").strip().upper()
        if val not in ORDER_TYPES:
            raise ValueError(f"Unsupported order_type {v!r}; expected one of {ORDER_TYPES}")
        return val

    @model_validator(mode="after")
    def _validate_limit_price(self) -> "AuctionOrder":
        if self.order_type not in MARKET_ORDER_TYPES and self.limit_price is None:
            raise ValueError(f"limit_price is required for order_type={self.order_type}")
        return self


class PriceLevelMatch(BaseModel):
    """Aggregated auction match state at a single candidate price level."""

    price: float
    cum_buy_shares: int
    cum_sell_shares: int
    paired_shares: int
    imbalance_shares: int
    imbalance_side: str


class ClearingPriceResult(BaseModel):
    """Output of deterministic NYSE Rule 7.35P auction clearing-price calculation."""

    clearing_price: float
    reference_price: float
    paired_shares: int
    imbalance_shares: int
    imbalance_side: str
    dislocation_bps: float
    collar_clamped: bool
    lower_collar: Optional[float]
    upper_collar: Optional[float]
    price_ladder: List[PriceLevelMatch]


# ---------------------------------------------------------------------------
# Deterministic NYSE Rule 7.35P Clearing-Price Matcher
# ---------------------------------------------------------------------------

def _evaluate_price_level(orders: Sequence[AuctionOrder], price: float) -> PriceLevelMatch:
    cum_buy = 0
    cum_sell = 0
    for order in orders:
        is_market = order.order_type in MARKET_ORDER_TYPES
        if order.side == "BUY":
            if is_market or (order.limit_price is not None and price <= order.limit_price):
                cum_buy += order.quantity
        else:
            if is_market or (order.limit_price is not None and price >= order.limit_price):
                cum_sell += order.quantity

    paired = min(cum_buy, cum_sell)
    imbalance = abs(cum_buy - cum_sell)
    if cum_buy > cum_sell:
        side = "BUY"
    elif cum_sell > cum_buy:
        side = "SELL"
    else:
        side = "BALANCED"

    return PriceLevelMatch(
        price=float(price),
        cum_buy_shares=cum_buy,
        cum_sell_shares=cum_sell,
        paired_shares=paired,
        imbalance_shares=imbalance,
        imbalance_side=side,
    )


def compute_auction_clearing_price(
    orders: Sequence[AuctionOrder],
    reference_price: float,
    lower_collar: Optional[float] = None,
    upper_collar: Optional[float] = None,
) -> ClearingPriceResult:
    """Compute auction clearing price using NYSE Rule 7.35P hierarchy.

    Hierarchy:
    1. Maximize paired shares
    2. Minimize imbalance shares
    3. Minimize distance to `reference_price`

    If the selected price falls outside `[lower_collar, upper_collar]`, clamps to
    the breached collar and recomputes paired/imbalance/side at that clamped price.
    """
    if not math.isfinite(reference_price) or reference_price <= 0:
        raise ValueError(f"reference_price must be finite and > 0, got {reference_price!r}")
    if lower_collar is not None and (not math.isfinite(lower_collar) or lower_collar <= 0):
        raise ValueError(f"lower_collar must be finite and > 0, got {lower_collar!r}")
    if upper_collar is not None and (not math.isfinite(upper_collar) or upper_collar <= 0):
        raise ValueError(f"upper_collar must be finite and > 0, got {upper_collar!r}")
    if lower_collar is not None and upper_collar is not None and lower_collar > upper_collar:
        raise ValueError("lower_collar cannot exceed upper_collar")

    candidates = {float(reference_price)}
    for order in orders:
        if order.order_type not in MARKET_ORDER_TYPES and order.limit_price is not None:
            candidates.add(float(order.limit_price))
    if lower_collar is not None:
        candidates.add(float(lower_collar))
    if upper_collar is not None:
        candidates.add(float(upper_collar))

    sorted_prices = sorted(candidates)
    ladder = [_evaluate_price_level(orders, p) for p in sorted_prices]

    chosen = min(
        ladder,
        key=lambda lvl: (
            -lvl.paired_shares,
            lvl.imbalance_shares,
            abs(lvl.price - reference_price),
            lvl.price,
        ),
    )

    collar_clamped = False
    clamped_price = chosen.price
    if lower_collar is not None and chosen.price < lower_collar:
        clamped_price = float(lower_collar)
        collar_clamped = True
    elif upper_collar is not None and chosen.price > upper_collar:
        clamped_price = float(upper_collar)
        collar_clamped = True

    if collar_clamped:
        chosen = _evaluate_price_level(orders, clamped_price)

    dislocation_bps = ((chosen.price - reference_price) / reference_price) * 10000.0
    return ClearingPriceResult(
        clearing_price=chosen.price,
        reference_price=float(reference_price),
        paired_shares=chosen.paired_shares,
        imbalance_shares=chosen.imbalance_shares,
        imbalance_side=chosen.imbalance_side,
        dislocation_bps=dislocation_bps,
        collar_clamped=collar_clamped,
        lower_collar=lower_collar,
        upper_collar=upper_collar,
        price_ladder=ladder,
    )


# ---------------------------------------------------------------------------
# NYSE Auction Clock
# ---------------------------------------------------------------------------

def get_nyse_auction_clock(now_utc: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    """Return current NYSE auction phase, countdown, and MOC freeze state."""
    if now_utc is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    elif now_utc.tzinfo is None:
        now = now_utc.replace(tzinfo=datetime.timezone.utc)
    else:
        now = now_utc.astimezone(datetime.timezone.utc)

    et_tz = _get_et_tz()
    now_et = now.astimezone(et_tz)
    today_et = now_et.date()
    is_market_day = is_nyse_trading_day(today_et)

    open_dt_et = datetime.datetime.combine(today_et, datetime.time(9, 30), tzinfo=et_tz)
    pre_open_dt_et = datetime.datetime.combine(today_et, datetime.time(9, 20), tzinfo=et_tz)
    close_time = nyse_session_close_time(today_et)
    close_dt_et = datetime.datetime.combine(today_et, close_time, tzinfo=et_tz)
    early_close_imb_dt_et = close_dt_et - datetime.timedelta(minutes=15)
    reg_close_dt_et = close_dt_et - datetime.timedelta(minutes=10)

    moc_freeze_active = False

    if not is_market_day:
        next_day = next_nyse_trading_day(today_et)
        next_auction_dt = datetime.datetime.combine(next_day, datetime.time(9, 30), tzinfo=et_tz)
        phase = "WEEKEND_CLOSED"
        active_auction_type = "OPEN"
    elif now_et < pre_open_dt_et:
        next_auction_dt = open_dt_et
        phase = "PRE_MARKET_IDLE"
        active_auction_type = "OPEN"
    elif now_et < open_dt_et:
        next_auction_dt = open_dt_et
        phase = "PRE_OPEN_DISSEMINATION"
        active_auction_type = "OPEN"
    elif now_et < early_close_imb_dt_et:
        next_auction_dt = close_dt_et
        phase = "CONTINUOUS_TRADING"
        active_auction_type = "CLOSE"
    elif now_et < reg_close_dt_et:
        next_auction_dt = close_dt_et
        phase = "EARLY_CLOSE_IMBALANCE"
        active_auction_type = "CLOSE"
    elif now_et < close_dt_et:
        next_auction_dt = close_dt_et
        phase = "REGULATORY_CLOSE_WINDOW"
        active_auction_type = "CLOSE"
        moc_freeze_active = True
    else:
        next_day = next_nyse_trading_day(today_et)
        next_auction_dt = datetime.datetime.combine(next_day, datetime.time(9, 30), tzinfo=et_tz)
        phase = "POST_CLOSE"
        active_auction_type = "OPEN"

    seconds_to_next = max(0, int((next_auction_dt - now_et).total_seconds()))

    return {
        "timestamp_utc": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "timestamp_et": now_et.strftime("%Y-%m-%d %H:%M:%S"),
        "weekday": now_et.strftime("%A"),
        "is_market_day": is_market_day,
        "phase": phase,
        "active_auction_type": active_auction_type,
        "next_auction_time_et": next_auction_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "seconds_to_next_auction": seconds_to_next,
        "moc_freeze_active": moc_freeze_active,
    }


# ---------------------------------------------------------------------------
# NYSE Pillar / JSON Feed Parser
# ---------------------------------------------------------------------------

def _detect_delimiter(sample: str) -> str:
    first_line = next((line for line in sample.splitlines() if line.strip()), "")
    if not first_line:
        return ","
    counts = {d: first_line.count(d) for d in (",", "\t", "|", ";")}
    best = max(counts, key=lambda d: counts[d])
    return best if counts[best] > 0 else ","


def _canonicalize_row(row: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in row.items():
        if key is None:
            continue
        canonical = _FIELD_ALIASES.get(_normalize_header(str(key)))
        if canonical and canonical not in out:
            out[canonical] = value
    return out


def parse_nyse_imbalance_rows(
    rows: Sequence[Dict[str, Any]],
    default_source: str = "nyse_pillar_csv",
    is_synthetic: bool = False,
) -> Tuple[List[AuctionImbalanceSnapshot], List[str]]:
    """Parse normalized or aliased row dictionaries into `AuctionImbalanceSnapshot` objects.

    Malformed rows are skipped safely and logged in the returned warnings list.
    """
    snapshots: List[AuctionImbalanceSnapshot] = []
    warnings: List[str] = []
    fallback_ts = _utc_now_iso()

    for idx, raw_row in enumerate(rows, start=1):
        if not isinstance(raw_row, dict):
            warnings.append(f"Row {idx}: skipped non-dict entry.")
            continue

        row = _canonicalize_row(raw_row)
        symbol = str(row.get("symbol") or "").strip().upper()
        if not symbol:
            warnings.append(f"Row {idx}: missing symbol; skipped.")
            continue

        try:
            auction_type = _normalize_auction_type(row.get("auction_type", "CLOSE"))
            imbalance_side = _normalize_imbalance_side(row.get("imbalance_side", "BALANCED"))

            ref_price = _parse_number(row.get("reference_price"))
            if ref_price is None or ref_price <= 0:
                warnings.append(f"Row {idx} ({symbol}): invalid or missing reference_price; skipped.")
                continue

            cont_price = _parse_number(row.get("continuous_book_clearing_price"))
            close_only_price = _parse_number(row.get("closing_only_clearing_price"))
            ind_price = _parse_number(row.get("indicative_match_price"))

            if ind_price is None or ind_price <= 0:
                if close_only_price is not None and close_only_price > 0:
                    ind_price = close_only_price
                elif cont_price is not None and cont_price > 0:
                    ind_price = cont_price
                else:
                    ind_price = ref_price
                    warnings.append(
                        f"Row {idx} ({symbol}): indicative_match_price missing; defaulted to reference_price."
                    )

            paired_num = _parse_number(row.get("paired_shares"))
            total_imb_num = _parse_number(row.get("total_imbalance_shares"))
            mkt_imb_num = _parse_number(row.get("market_imbalance_shares"))

            paired_shares = int(round(paired_num)) if paired_num is not None else 0
            total_imb = int(round(total_imb_num)) if total_imb_num is not None else 0
            mkt_imb = int(round(mkt_imb_num)) if mkt_imb_num is not None else 0

            if paired_shares < 0 or total_imb < 0 or mkt_imb < 0:
                warnings.append(f"Row {idx} ({symbol}): negative share quantity; skipped.")
                continue

            if total_imb == 0:
                imbalance_side = "BALANCED"

            lower_collar = _parse_number(row.get("lower_collar"))
            upper_collar = _parse_number(row.get("upper_collar"))
            if lower_collar is not None and lower_collar <= 0:
                lower_collar = None
            if upper_collar is not None and upper_collar <= 0:
                upper_collar = None

            ts_utc = _parse_timestamp_utc(row.get("timestamp_utc")) or fallback_ts
            secs_num = _parse_number(row.get("seconds_to_auction"))
            secs_to_auction = int(round(secs_num)) if secs_num is not None else 0

            default_auction_time = "09:30:00" if auction_type == "OPEN" else "16:00:00"
            auction_time_et = str(row.get("auction_time_et") or default_auction_time).strip()
            freeze_status = str(row.get("freeze_status") or "OPEN").strip().upper()
            if freeze_status not in FREEZE_STATUSES:
                freeze_status = "OPEN"

            sector = str(row.get("sector") or "").strip()
            if not sector:
                sector = str(NYSE_DEFAULT_UNIVERSE.get(symbol, {}).get("sector", "Other"))

            snap = AuctionImbalanceSnapshot(
                symbol=symbol,
                venue=str(row.get("venue") or "NYSE"),
                auction_type=auction_type,
                sector=sector,
                timestamp_utc=ts_utc,
                auction_time_et=auction_time_et,
                seconds_to_auction=secs_to_auction,
                freeze_status=freeze_status,
                imbalance_side=imbalance_side,
                total_imbalance_shares=total_imb,
                market_imbalance_shares=mkt_imb,
                paired_shares=paired_shares,
                reference_price=ref_price,
                indicative_match_price=ind_price,
                continuous_book_clearing_price=cont_price if (cont_price and cont_price > 0) else None,
                closing_only_clearing_price=close_only_price if (close_only_price and close_only_price > 0) else None,
                lower_collar=lower_collar,
                upper_collar=upper_collar,
                data_source=str(row.get("data_source") or default_source),
                is_synthetic=is_synthetic,
            )
            snapshots.append(snap)
        except Exception as exc:
            warnings.append(f"Row {idx} ({symbol}): failed validation ({exc}); skipped.")

    return snapshots, warnings


def parse_nyse_imbalance_csv(
    csv_text: str,
    default_source: str = "nyse_pillar_csv",
    is_synthetic: bool = False,
) -> Tuple[List[AuctionImbalanceSnapshot], List[str]]:
    """Parse CSV, TSV, pipe-, or semicolon-delimited NYSE imbalance text."""
    text = (csv_text or "").strip()
    if not text:
        return [], ["Empty CSV input."]
    delimiter = _detect_delimiter(text)
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        return [], ["CSV header row is missing."]
    rows = list(reader)
    return parse_nyse_imbalance_rows(rows, default_source=default_source, is_synthetic=is_synthetic)


# ---------------------------------------------------------------------------
# SQLite Persistence Store
# ---------------------------------------------------------------------------

class NYSEImbalanceStore:
    """SQLite storage for NYSE auction imbalance snapshots."""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS imbalance_snapshots (
                    symbol TEXT NOT NULL,
                    venue TEXT NOT NULL,
                    auction_type TEXT NOT NULL,
                    sector TEXT NOT NULL,
                    timestamp_utc TEXT NOT NULL,
                    timestamp_et TEXT NOT NULL,
                    auction_time_et TEXT NOT NULL,
                    seconds_to_auction INTEGER NOT NULL,
                    freeze_status TEXT NOT NULL,
                    imbalance_side TEXT NOT NULL,
                    total_imbalance_shares INTEGER NOT NULL,
                    market_imbalance_shares INTEGER NOT NULL,
                    paired_shares INTEGER NOT NULL,
                    reference_price REAL NOT NULL,
                    indicative_match_price REAL NOT NULL,
                    continuous_book_clearing_price REAL,
                    closing_only_clearing_price REAL,
                    lower_collar REAL,
                    upper_collar REAL,
                    data_source TEXT NOT NULL,
                    is_synthetic INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (symbol, auction_type, timestamp_utc)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_imbalance_sym_type_ts
                ON imbalance_snapshots (symbol, auction_type, timestamp_utc)
                """
            )
            conn.commit()

    @staticmethod
    def _row_to_snapshot(row: sqlite3.Row) -> AuctionImbalanceSnapshot:
        return AuctionImbalanceSnapshot(
            symbol=row["symbol"],
            venue=row["venue"],
            auction_type=row["auction_type"],
            sector=row["sector"],
            timestamp_utc=row["timestamp_utc"],
            timestamp_et=row["timestamp_et"],
            auction_time_et=row["auction_time_et"],
            seconds_to_auction=row["seconds_to_auction"],
            freeze_status=row["freeze_status"],
            imbalance_side=row["imbalance_side"],
            total_imbalance_shares=row["total_imbalance_shares"],
            market_imbalance_shares=row["market_imbalance_shares"],
            paired_shares=row["paired_shares"],
            reference_price=row["reference_price"],
            indicative_match_price=row["indicative_match_price"],
            continuous_book_clearing_price=row["continuous_book_clearing_price"],
            closing_only_clearing_price=row["closing_only_clearing_price"],
            lower_collar=row["lower_collar"],
            upper_collar=row["upper_collar"],
            data_source=row["data_source"],
            is_synthetic=bool(row["is_synthetic"]),
        )

    def upsert_snapshots(self, snapshots: Sequence[AuctionImbalanceSnapshot]) -> int:
        if not snapshots:
            return 0
        sql = """
            INSERT OR REPLACE INTO imbalance_snapshots (
                symbol, venue, auction_type, sector, timestamp_utc, timestamp_et,
                auction_time_et, seconds_to_auction, freeze_status, imbalance_side,
                total_imbalance_shares, market_imbalance_shares, paired_shares,
                reference_price, indicative_match_price,
                continuous_book_clearing_price, closing_only_clearing_price,
                lower_collar, upper_collar, data_source, is_synthetic
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        payload = [
            (
                s.symbol,
                s.venue,
                s.auction_type,
                s.sector,
                s.timestamp_utc,
                s.timestamp_et,
                s.auction_time_et,
                s.seconds_to_auction,
                s.freeze_status,
                s.imbalance_side,
                s.total_imbalance_shares,
                s.market_imbalance_shares,
                s.paired_shares,
                s.reference_price,
                s.indicative_match_price,
                s.continuous_book_clearing_price,
                s.closing_only_clearing_price,
                s.lower_collar,
                s.upper_collar,
                s.data_source,
                1 if s.is_synthetic else 0,
            )
            for s in snapshots
        ]
        with contextlib.closing(self._connect()) as conn:
            conn.executemany(sql, payload)
            conn.commit()
        return len(payload)

    def get_latest_snapshots(
        self,
        auction_type: str = "CLOSE",
        symbols: Optional[Sequence[str]] = None,
        limit: int = 100,
        include_synthetic: bool = False,
    ) -> List[AuctionImbalanceSnapshot]:
        norm_type = _normalize_auction_type(auction_type)
        params: List[Any] = [norm_type]
        filters = ["auction_type = ?"]
        if not include_synthetic:
            filters.append("is_synthetic = 0")
        if symbols:
            clean_syms = [s.strip().upper() for s in symbols if s and s.strip()]
            if not clean_syms:
                return []
            placeholders = ", ".join("?" for _ in clean_syms)
            filters.append(f"symbol IN ({placeholders})")
            params.extend(clean_syms)

        where_clause = " AND ".join(filters)
        sql = f"""
            SELECT s.*
            FROM imbalance_snapshots s
            INNER JOIN (
                SELECT symbol, MAX(timestamp_utc) AS max_ts
                FROM imbalance_snapshots
                WHERE {where_clause}
                GROUP BY symbol
            ) latest
                ON s.symbol = latest.symbol AND s.timestamp_utc = latest.max_ts
            WHERE s.auction_type = ?
            {"AND s.is_synthetic = 0" if not include_synthetic else ""}
            ORDER BY (s.total_imbalance_shares * s.indicative_match_price) DESC
            LIMIT ?
        """
        query_params = params + [norm_type, max(1, int(limit))]
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(sql, query_params).fetchall()
        return [self._row_to_snapshot(r) for r in rows]

    def get_symbol_history(
        self,
        symbol: str,
        auction_type: str = "CLOSE",
        limit: int = 60,
        include_synthetic: bool = False,
    ) -> List[AuctionImbalanceSnapshot]:
        sym = symbol.strip().upper()
        norm_type = _normalize_auction_type(auction_type)
        sql = f"""
            SELECT *
            FROM (
                SELECT *
                FROM imbalance_snapshots
                WHERE symbol = ? AND auction_type = ?
                {"AND is_synthetic = 0" if not include_synthetic else ""}
                ORDER BY timestamp_utc DESC
                LIMIT ?
            ) sub
            ORDER BY timestamp_utc ASC
        """
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(sql, (sym, norm_type, max(1, int(limit)))).fetchall()
        return [self._row_to_snapshot(r) for r in rows]

    def clear(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute("DELETE FROM imbalance_snapshots")
            conn.commit()


# ---------------------------------------------------------------------------
# Opt-In Deterministic Synthetic Simulator
# ---------------------------------------------------------------------------

class SyntheticNYSEImbalanceSimulator:
    """Deterministic synthetic NYSE auction simulator (strictly opt-in via sim=True)."""

    def generate_snapshot_universe(
        self,
        auction_type: str = "CLOSE",
        symbols: Optional[Sequence[str]] = None,
        seed: int = 42,
    ) -> List[AuctionImbalanceSnapshot]:
        norm_type = _normalize_auction_type(auction_type)
        rng = random.Random(seed)
        selected = (
            [s.strip().upper() for s in symbols if s and s.strip()]
            if symbols
            else list(NYSE_DEFAULT_UNIVERSE.keys())
        )
        auction_time_et = "09:30:00" if norm_type == "OPEN" else "16:00:00"
        et_tz = _get_et_tz()
        today = datetime.datetime.now(et_tz).date()
        base_hour, base_min = (9, 25) if norm_type == "OPEN" else (15, 55)
        snap_dt_et = datetime.datetime.combine(today, datetime.time(base_hour, base_min), tzinfo=et_tz)
        ts_utc = snap_dt_et.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")

        snapshots: List[AuctionImbalanceSnapshot] = []
        for idx, sym in enumerate(selected):
            meta = NYSE_DEFAULT_UNIVERSE.get(sym, {"sector": "Other", "ref_price": 100.0})
            ref_price = float(meta["ref_price"])
            lower_collar = round(ref_price * 0.98, 2)
            upper_collar = round(ref_price * 1.02, 2)

            # Deterministic mix of BUY, SELL, and occasional BALANCED
            roll = rng.random()
            if idx == 0:
                side = "BUY"
            elif idx == 1:
                side = "SELL"
            elif roll < 0.45:
                side = "BUY"
            elif roll < 0.90:
                side = "SELL"
            else:
                side = "BALANCED"

            paired_shares = rng.randint(180_000, 1_900_000)
            if side == "BALANCED":
                total_imb = 0
                mkt_imb = 0
                disloc_bps = rng.uniform(-3.0, 3.0)
            else:
                total_imb = rng.randint(25_000, 480_000)
                mkt_imb = int(total_imb * rng.uniform(0.15, 0.55))
                direction = 1.0 if side == "BUY" else -1.0
                disloc_bps = direction * rng.uniform(8.0, 185.0)

            ind_price = round(ref_price * (1.0 + disloc_bps / 10000.0), 2)
            cont_price = round(ref_price * (1.0 + disloc_bps * 0.72 / 10000.0), 2)
            close_only_price = round(ref_price * (1.0 + disloc_bps * 1.08 / 10000.0), 2)

            snapshots.append(
                AuctionImbalanceSnapshot(
                    symbol=sym,
                    venue="NYSE",
                    auction_type=norm_type,
                    sector=str(meta["sector"]),
                    timestamp_utc=ts_utc,
                    timestamp_et=snap_dt_et.strftime("%Y-%m-%d %H:%M:%S"),
                    auction_time_et=auction_time_et,
                    seconds_to_auction=300,
                    freeze_status="FROZEN" if norm_type == "CLOSE" else "OPEN",
                    imbalance_side=side,
                    total_imbalance_shares=total_imb,
                    market_imbalance_shares=mkt_imb,
                    paired_shares=paired_shares,
                    reference_price=ref_price,
                    indicative_match_price=max(0.01, ind_price),
                    continuous_book_clearing_price=max(0.01, cont_price),
                    closing_only_clearing_price=max(0.01, close_only_price),
                    lower_collar=lower_collar,
                    upper_collar=upper_collar,
                    data_source="synthetic_sim",
                    is_synthetic=True,
                )
            )
        return snapshots

    def generate_symbol_trajectory(
        self,
        symbol: str,
        auction_type: str = "CLOSE",
        steps: int = 20,
        seed: int = 42,
    ) -> List[AuctionImbalanceSnapshot]:
        sym = symbol.strip().upper()
        norm_type = _normalize_auction_type(auction_type)
        num_steps = max(2, int(steps))
        # Seed deterministically per symbol + caller seed so trajectories differ cleanly across tickers
        sym_offset = sum(ord(ch) for ch in sym)
        rng = random.Random(seed + sym_offset)

        meta = NYSE_DEFAULT_UNIVERSE.get(sym, {"sector": "Other", "ref_price": 100.0})
        ref_price = float(meta["ref_price"])
        lower_collar = round(ref_price * 0.98, 2)
        upper_collar = round(ref_price * 1.02, 2)

        et_tz = _get_et_tz()
        today = datetime.datetime.now(et_tz).date()
        start_time = datetime.time(9, 20) if norm_type == "OPEN" else datetime.time(15, 50)
        end_time = datetime.time(9, 30) if norm_type == "OPEN" else datetime.time(16, 0)
        start_dt = datetime.datetime.combine(today, start_time, tzinfo=et_tz)
        end_dt = datetime.datetime.combine(today, end_time, tzinfo=et_tz)
        total_window_sec = int((end_dt - start_dt).total_seconds())
        auction_time_et = end_time.strftime("%H:%M:%S")

        paired = rng.randint(80_000, 260_000)
        signed_imb = (1 if rng.random() >= 0.5 else -1) * rng.randint(90_000, 320_000)
        is_high_beta = sym in _HIGH_BETA_SYMBOLS
        flip_step = num_steps // 2 if is_high_beta else -1

        history: List[AuctionImbalanceSnapshot] = []
        for i in range(num_steps):
            frac = i / (num_steps - 1)
            step_dt_et = start_dt + datetime.timedelta(seconds=round(total_window_sec * frac))
            ts_utc = step_dt_et.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
            secs_left = max(0, int((end_dt - step_dt_et).total_seconds()))

            if i > 0:
                # Paired shares strictly increase monotonically across the 10-minute window
                paired += rng.randint(20_000, 110_000)
                if i == flip_step:
                    # Simulate sudden D-Quote opposite-side sweep causing side flip
                    signed_imb = -int(math.copysign(max(35_000, abs(signed_imb) * 0.65), signed_imb))
                else:
                    # Partial absorption / jitter toward auction match
                    absorption = rng.uniform(0.76, 1.06)
                    jitter = rng.randint(-28_000, 28_000)
                    signed_imb = int(signed_imb * absorption + jitter)

            if abs(signed_imb) < 2_500:
                side = "BALANCED"
                total_imb = 0
                mkt_imb = 0
            else:
                side = "BUY" if signed_imb > 0 else "SELL"
                total_imb = abs(signed_imb)
                mkt_imb = int(total_imb * rng.uniform(0.15, 0.45))

            # Price dislocation converges gently as paired liquidity deepens
            pressure_ratio = signed_imb / max(1, paired + total_imb)
            convergence = 1.0 - 0.35 * frac
            disloc_bps = pressure_ratio * 240.0 * convergence + rng.uniform(-6.0, 6.0)
            ind_price = round(ref_price * (1.0 + disloc_bps / 10000.0), 2)
            cont_price = round(ref_price * (1.0 + disloc_bps * 0.78 / 10000.0), 2)
            close_only_price = round(ref_price * (1.0 + disloc_bps * 1.12 / 10000.0), 2)

            history.append(
                AuctionImbalanceSnapshot(
                    symbol=sym,
                    venue="NYSE",
                    auction_type=norm_type,
                    sector=str(meta["sector"]),
                    timestamp_utc=ts_utc,
                    timestamp_et=step_dt_et.strftime("%Y-%m-%d %H:%M:%S"),
                    auction_time_et=auction_time_et,
                    seconds_to_auction=secs_left,
                    freeze_status="FROZEN" if norm_type == "CLOSE" else "OPEN",
                    imbalance_side=side,
                    total_imbalance_shares=total_imb,
                    market_imbalance_shares=mkt_imb,
                    paired_shares=paired,
                    reference_price=ref_price,
                    indicative_match_price=max(0.01, ind_price),
                    continuous_book_clearing_price=max(0.01, cont_price),
                    closing_only_clearing_price=max(0.01, close_only_price),
                    lower_collar=lower_collar,
                    upper_collar=upper_collar,
                    data_source="synthetic_sim",
                    is_synthetic=True,
                )
            )
        return history


# ---------------------------------------------------------------------------
# Analytics & Service Facade
# ---------------------------------------------------------------------------

class NYSEImbalanceService:
    """High-level service combining SQLite storage, simulator, parser, and analytics."""

    def __init__(
        self,
        store: Optional[NYSEImbalanceStore] = None,
        simulator: Optional[SyntheticNYSEImbalanceSimulator] = None,
    ) -> None:
        self.store = store if store is not None else NYSEImbalanceStore()
        self.simulator = simulator if simulator is not None else SyntheticNYSEImbalanceSimulator()

    @staticmethod
    def compute_market_summary(snapshots: Sequence[AuctionImbalanceSnapshot]) -> Dict[str, Any]:
        if not snapshots:
            return {
                "total_symbols": 0,
                "buy_count": 0,
                "sell_count": 0,
                "balanced_count": 0,
                "net_imbalance_notional": 0.0,
                "gross_imbalance_notional": 0.0,
                "total_paired_notional": 0.0,
                "avg_dislocation_bps": 0.0,
                "collar_risk_count": 0,
                "buy_pressure_pct": 50.0,
                "sell_pressure_pct": 50.0,
                "top_buy_imbalances": [],
                "top_sell_imbalances": [],
                "sector_breakdown": [],
            }

        buy_snaps = [s for s in snapshots if s.imbalance_side == "BUY"]
        sell_snaps = [s for s in snapshots if s.imbalance_side == "SELL"]
        balanced_count = len(snapshots) - len(buy_snaps) - len(sell_snaps)

        net_imb_notional = sum(s.imbalance_notional for s in snapshots)
        gross_imb_notional = sum(s.abs_imbalance_notional for s in snapshots)
        total_paired_notional = sum(s.paired_notional for s in snapshots)
        avg_dislocation_bps = sum(s.clearing_dislocation_bps for s in snapshots) / len(snapshots)
        collar_risk_count = sum(1 for s in snapshots if s.collar_breach_risk)

        total_buy_imp = sum(s.buy_shares_implied * s.indicative_match_price for s in snapshots)
        total_sell_imp = sum(s.sell_shares_implied * s.indicative_match_price for s in snapshots)
        total_imp = total_buy_imp + total_sell_imp
        buy_pressure_pct = (total_buy_imp / total_imp) * 100.0 if total_imp > 0 else 50.0
        sell_pressure_pct = 100.0 - buy_pressure_pct

        top_buy = sorted(buy_snaps, key=lambda s: s.imbalance_notional, reverse=True)[:5]
        top_sell = sorted(sell_snaps, key=lambda s: s.imbalance_notional)[:5]

        sector_agg: Dict[str, Dict[str, Any]] = {}
        for s in snapshots:
            bucket = sector_agg.setdefault(
                s.sector,
                {
                    "sector": s.sector,
                    "net_imbalance_notional": 0.0,
                    "paired_notional": 0.0,
                    "buy_count": 0,
                    "sell_count": 0,
                    "symbol_count": 0,
                },
            )
            bucket["net_imbalance_notional"] += s.imbalance_notional
            bucket["paired_notional"] += s.paired_notional
            bucket["symbol_count"] += 1
            if s.imbalance_side == "BUY":
                bucket["buy_count"] += 1
            elif s.imbalance_side == "SELL":
                bucket["sell_count"] += 1

        sector_breakdown = sorted(
            sector_agg.values(),
            key=lambda item: abs(item["net_imbalance_notional"]),
            reverse=True,
        )

        return {
            "total_symbols": len(snapshots),
            "buy_count": len(buy_snaps),
            "sell_count": len(sell_snaps),
            "balanced_count": balanced_count,
            "net_imbalance_notional": net_imb_notional,
            "gross_imbalance_notional": gross_imb_notional,
            "total_paired_notional": total_paired_notional,
            "avg_dislocation_bps": avg_dislocation_bps,
            "collar_risk_count": collar_risk_count,
            "buy_pressure_pct": buy_pressure_pct,
            "sell_pressure_pct": sell_pressure_pct,
            "top_buy_imbalances": [s.to_enriched_dict() for s in top_buy],
            "top_sell_imbalances": [s.to_enriched_dict() for s in top_sell],
            "sector_breakdown": sector_breakdown,
        }

    @staticmethod
    def compute_trajectory_analytics(history: Sequence[AuctionImbalanceSnapshot]) -> Dict[str, Any]:
        if not history:
            return {
                "delta_imbalance_shares": 0,
                "delta_imbalance_notional": 0.0,
                "paired_growth_shares": 0,
                "paired_growth_pct": 0.0,
                "side_flipped": False,
                "flip_count": 0,
                "price_drift_bps": 0.0,
                "latest": None,
            }

        first = history[0]
        latest = history[-1]
        delta_imb_shares = latest.signed_imbalance_shares - first.signed_imbalance_shares
        delta_imb_notional = latest.imbalance_notional - first.imbalance_notional
        paired_growth_shares = latest.paired_shares - first.paired_shares
        paired_growth_pct = (
            (paired_growth_shares / first.paired_shares) * 100.0
            if first.paired_shares > 0
            else 0.0
        )

        flip_count = 0
        prev_side: Optional[str] = None
        for snap in history:
            if snap.imbalance_side in ("BUY", "SELL"):
                if prev_side is not None and snap.imbalance_side != prev_side:
                    flip_count += 1
                prev_side = snap.imbalance_side

        price_drift_bps = (
            ((latest.indicative_match_price - first.indicative_match_price) / first.indicative_match_price)
            * 10000.0
        )

        return {
            "delta_imbalance_shares": delta_imb_shares,
            "delta_imbalance_notional": delta_imb_notional,
            "paired_growth_shares": paired_growth_shares,
            "paired_growth_pct": paired_growth_pct,
            "side_flipped": flip_count > 0,
            "flip_count": flip_count,
            "price_drift_bps": price_drift_bps,
            "latest": latest.to_enriched_dict(),
        }

    def get_snapshot(
        self,
        auction_type: str = "CLOSE",
        symbols: Optional[Sequence[str]] = None,
        sim: bool = False,
        limit: int = 50,
    ) -> Dict[str, Any]:
        norm_type = _normalize_auction_type(auction_type)
        clock = get_nyse_auction_clock()

        if sim:
            snaps = self.simulator.generate_snapshot_universe(
                auction_type=norm_type,
                symbols=symbols,
                seed=42,
            )
            snaps = sorted(snaps, key=lambda s: s.abs_imbalance_notional, reverse=True)[: max(1, int(limit))]
            return {
                "clock": clock,
                "auction_type": norm_type,
                "is_synthetic": True,
                "data_source": "synthetic_sim",
                "summary": self.compute_market_summary(snaps),
                "snapshots": [s.to_enriched_dict() for s in snaps],
                "warnings": [
                    "SYNTHETIC_SIM mode active — simulated NYSE auction imbalance data for exploration/testing."
                ],
            }

        snaps = self.store.get_latest_snapshots(
            auction_type=norm_type,
            symbols=symbols,
            limit=limit,
            include_synthetic=False,
        )
        if not snaps:
            return {
                "clock": clock,
                "auction_type": norm_type,
                "is_synthetic": False,
                "data_source": "live_none",
                "summary": self.compute_market_summary([]),
                "snapshots": [],
                "warnings": [
                    "No live NYSE Pillar / Massive NOI / uploaded CSV imbalance snapshots are currently loaded. "
                    "Ingest a real feed via ingest_csv()/ingest_rows() or pass sim=True for synthetic exploration."
                ],
            }

        sources = sorted({s.data_source for s in snaps})
        return {
            "clock": clock,
            "auction_type": norm_type,
            "is_synthetic": False,
            "data_source": sources[0] if len(sources) == 1 else "mixed_live",
            "summary": self.compute_market_summary(snaps),
            "snapshots": [s.to_enriched_dict() for s in snaps],
            "warnings": [],
        }

    def get_history(
        self,
        symbol: str,
        auction_type: str = "CLOSE",
        sim: bool = False,
        limit: int = 60,
    ) -> Dict[str, Any]:
        sym = symbol.strip().upper()
        norm_type = _normalize_auction_type(auction_type)
        clock = get_nyse_auction_clock()

        if sim:
            history = self.simulator.generate_symbol_trajectory(
                symbol=sym,
                auction_type=norm_type,
                steps=min(max(2, int(limit)), 20),
                seed=42,
            )
            return {
                "clock": clock,
                "symbol": sym,
                "auction_type": norm_type,
                "is_synthetic": True,
                "data_source": "synthetic_sim",
                "analytics": self.compute_trajectory_analytics(history),
                "history": [s.to_enriched_dict() for s in history],
                "warnings": [
                    "SYNTHETIC_SIM mode active — simulated NYSE auction trajectory for exploration/testing."
                ],
            }

        history = self.store.get_symbol_history(
            symbol=sym,
            auction_type=norm_type,
            limit=limit,
            include_synthetic=False,
        )
        if not history:
            return {
                "clock": clock,
                "symbol": sym,
                "auction_type": norm_type,
                "is_synthetic": False,
                "data_source": "live_none",
                "analytics": self.compute_trajectory_analytics([]),
                "history": [],
                "warnings": [
                    f"No live imbalance history found for {sym} ({norm_type}). "
                    "Ingest a real feed via ingest_csv()/ingest_rows() or pass sim=True for synthetic exploration."
                ],
            }

        sources = sorted({s.data_source for s in history})
        return {
            "clock": clock,
            "symbol": sym,
            "auction_type": norm_type,
            "is_synthetic": False,
            "data_source": sources[0] if len(sources) == 1 else "mixed_live",
            "analytics": self.compute_trajectory_analytics(history),
            "history": [s.to_enriched_dict() for s in history],
            "warnings": [],
        }

    def ingest_csv(self, csv_text: str, default_source: str = "user_upload") -> Dict[str, Any]:
        snapshots, warnings = parse_nyse_imbalance_csv(
            csv_text,
            default_source=default_source,
            is_synthetic=False,
        )
        inserted = self.store.upsert_snapshots(snapshots)
        return {
            "ingested_count": inserted,
            "symbols": sorted({s.symbol for s in snapshots}),
            "warnings": warnings,
        }

    def ingest_rows(
        self,
        rows: Sequence[Dict[str, Any]],
        default_source: str = "user_upload",
    ) -> Dict[str, Any]:
        snapshots, warnings = parse_nyse_imbalance_rows(
            rows,
            default_source=default_source,
            is_synthetic=False,
        )
        inserted = self.store.upsert_snapshots(snapshots)
        return {
            "ingested_count": inserted,
            "symbols": sorted({s.symbol for s in snapshots}),
            "warnings": warnings,
        }


__all__ = [
    "AUCTION_TYPES",
    "AUCTION_TYPE_ALIASES",
    "DEFAULT_DB_PATH",
    "FREEZE_STATUSES",
    "IMBALANCE_SIDES",
    "IMBALANCE_SIDE_ALIASES",
    "NYSE_DEFAULT_UNIVERSE",
    "ORDER_TYPES",
    "AuctionImbalanceSnapshot",
    "AuctionOrder",
    "ClearingPriceResult",
    "NYSEImbalanceService",
    "NYSEImbalanceStore",
    "PriceLevelMatch",
    "SyntheticNYSEImbalanceSimulator",
    "compute_auction_clearing_price",
    "get_nyse_auction_clock",
    "parse_nyse_imbalance_csv",
    "parse_nyse_imbalance_rows",
]
