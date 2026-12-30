"""Configuration loader for the Meridian V3 Terminal."""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Optional

try:
    from dotenv import load_dotenv

    load_dotenv(override=False)
except Exception:  # pragma: no cover - optional dotenv
    pass

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SEC_IDENTITY = "MeridianResearch desk@meridian.local"
DEFAULT_TERMINAL_PORT = 8080
DEFAULT_DEEP_RESEARCHER_URL = "http://127.0.0.1:8000"
DEFAULT_DEEP_RESEARCHER_TIMEOUT = 20.0


def _parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    norm = value.strip().lower()
    if norm in {"1", "true", "yes", "on"}:
        return True
    if norm in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_int(value: Optional[str], default: int) -> int:
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def _parse_float(value: Optional[str], default: float) -> float:
    if value is None or not value.strip():
        return default
    try:
        num = float(value.strip())
        if num != num:  # NaN guard
            return default
        return num
    except ValueError:
        return default


TERMINAL_PORT: int = _parse_int(
    os.getenv("MERIDIAN_TERMINAL_PORT") or os.getenv("TERMINAL_PORT"),
    DEFAULT_TERMINAL_PORT,
)
MERIDIAN_DEEP_RESEARCHER_URL: str = (
    os.getenv("MERIDIAN_DEEP_RESEARCHER_URL")
    or os.getenv("DEEP_RESEARCHER_SERVER_URL")
    or DEFAULT_DEEP_RESEARCHER_URL
).strip().rstrip("/") or DEFAULT_DEEP_RESEARCHER_URL


def _resolve_repo_path(raw: Optional[str], default_rel: str, root: Path) -> Path:
    text = (raw or "").strip() or default_rel
    p = Path(text)
    if p.is_absolute():
        return p
    return (root / p).resolve()


@dataclass
class TerminalConfig:
    """Runtime settings for Meridian Terminal providers, caching, and server."""

    repo_root: Path = REPO_ROOT
    market_feed: str = "iex"
    host: str = "127.0.0.1"
    port: int = DEFAULT_TERMINAL_PORT
    cache_db: Path = REPO_ROOT / "data" / "terminal_cache.db"

    sec_edgar_identity: str = DEFAULT_SEC_IDENTITY
    alpaca_api_key: str = ""
    alpaca_secret_key: str = ""
    finnhub_api_key: str = ""
    fred_api_key: str = ""
    massive_api_key: str = ""

    sim_mode: bool = False
    portfolio_file: Optional[Path] = None

    # Cache TTLs (seconds)
    edgar_statements_ttl: int = 86400
    edgar_filings_ttl: int = 21600
    fred_ttl: int = 43200
    news_ttl: int = 120
    finnhub_ttl: int = 300
    massive_ttl: int = 300

    # Rate limits (requests per minute / burst capacity)
    alpaca_rpm: int = 180
    alpaca_burst: int = 20
    finnhub_rpm: int = 55
    finnhub_burst: int = 10
    edgar_rpm: int = 8
    edgar_burst: int = 4
    fred_rpm: int = 60
    fred_burst: int = 10
    massive_rpm: int = 5
    massive_burst: int = 5

    # Upstream endpoints
    alpaca_data_base_url: str = "https://data.alpaca.markets"
    alpaca_stream_base_url: str = "wss://stream.data.alpaca.markets"
    massive_base_url: str = "https://api.massive.com"
    deep_researcher_url: str = DEFAULT_DEEP_RESEARCHER_URL
    deep_researcher_timeout: float = DEFAULT_DEEP_RESEARCHER_TIMEOUT

    @property
    def has_alpaca_keys(self) -> bool:
        return bool(self.alpaca_api_key and self.alpaca_secret_key)

    @property
    def has_finnhub_key(self) -> bool:
        return bool(self.finnhub_api_key)

    @property
    def has_fred_key(self) -> bool:
        return bool(self.fred_api_key)

    @property
    def has_massive_key(self) -> bool:
        return bool(self.massive_api_key)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["repo_root"] = str(self.repo_root)
        data["cache_db"] = str(self.cache_db)
        data["portfolio_file"] = str(self.portfolio_file) if self.portfolio_file else None
        # Redact secret values
        data["alpaca_api_key"] = "***" if self.alpaca_api_key else ""
        data["alpaca_secret_key"] = "***" if self.alpaca_secret_key else ""
        data["finnhub_api_key"] = "***" if self.finnhub_api_key else ""
        data["fred_api_key"] = "***" if self.fred_api_key else ""
        data["massive_api_key"] = "***" if self.massive_api_key else ""
        return data


def get_config() -> TerminalConfig:
    """Build a TerminalConfig from current process environment variables."""
    repo_root = REPO_ROOT

    market_feed = (os.getenv("MERIDIAN_MARKET_FEED") or "iex").strip().lower() or "iex"
    host = (
        os.getenv("MERIDIAN_TERMINAL_HOST")
        or os.getenv("TERMINAL_HOST")
        or "127.0.0.1"
    ).strip() or "127.0.0.1"
    port = _parse_int(
        os.getenv("MERIDIAN_TERMINAL_PORT") or os.getenv("TERMINAL_PORT"),
        DEFAULT_TERMINAL_PORT,
    )
    cache_db = _resolve_repo_path(os.getenv("TERMINAL_CACHE_DB"), "data/terminal_cache.db", repo_root)

    sec_edgar_identity = (
        os.getenv("SEC_EDGAR_IDENTITY")
        or os.getenv("EDGAR_IDENTITY")
        or os.getenv("SEC_EDGAR_USER_AGENT")
        or DEFAULT_SEC_IDENTITY
    ).strip() or DEFAULT_SEC_IDENTITY

    alpaca_api_key = (os.getenv("ALPACA_API_KEY") or os.getenv("APCA_API_KEY_ID") or "").strip()
    alpaca_secret_key = (os.getenv("ALPACA_SECRET_KEY") or os.getenv("APCA_API_SECRET_KEY") or "").strip()
    finnhub_api_key = (os.getenv("FINNHUB_API_KEY") or "").strip()
    fred_api_key = (os.getenv("FRED_API_KEY") or "").strip()
    massive_api_key = (os.getenv("MASSIVE_API_KEY") or "").strip()
    sim_mode = _parse_bool(os.getenv("MERIDIAN_TERMINAL_SIM"), default=False)

    raw_portfolio = (os.getenv("MERIDIAN_PORTFOLIO_FILE") or "").strip()
    portfolio_file: Optional[Path] = None
    if raw_portfolio:
        p = Path(raw_portfolio)
        portfolio_file = p if p.is_absolute() else (repo_root / p).resolve()

    deep_researcher_url = (
        os.getenv("MERIDIAN_DEEP_RESEARCHER_URL")
        or os.getenv("DEEP_RESEARCHER_SERVER_URL")
        or DEFAULT_DEEP_RESEARCHER_URL
    ).strip().rstrip("/") or DEFAULT_DEEP_RESEARCHER_URL
    deep_researcher_timeout = max(
        1.0,
        _parse_float(os.getenv("MERIDIAN_DEEP_RESEARCHER_TIMEOUT"), DEFAULT_DEEP_RESEARCHER_TIMEOUT),
    )

    return TerminalConfig(
        repo_root=repo_root,
        market_feed=market_feed,
        host=host,
        port=port,
        cache_db=cache_db,
        sec_edgar_identity=sec_edgar_identity,
        alpaca_api_key=alpaca_api_key,
        alpaca_secret_key=alpaca_secret_key,
        finnhub_api_key=finnhub_api_key,
        fred_api_key=fred_api_key,
        massive_api_key=massive_api_key,
        sim_mode=sim_mode,
        portfolio_file=portfolio_file,
        edgar_statements_ttl=_parse_int(os.getenv("TERMINAL_EDGAR_STATEMENTS_TTL"), 86400),
        edgar_filings_ttl=_parse_int(os.getenv("TERMINAL_EDGAR_FILINGS_TTL"), 21600),
        fred_ttl=_parse_int(os.getenv("TERMINAL_FRED_TTL"), 43200),
        news_ttl=_parse_int(os.getenv("TERMINAL_NEWS_TTL"), 120),
        finnhub_ttl=_parse_int(os.getenv("TERMINAL_FINNHUB_TTL"), 300),
        massive_ttl=_parse_int(os.getenv("TERMINAL_MASSIVE_TTL"), 300),
        alpaca_rpm=_parse_int(os.getenv("TERMINAL_ALPACA_RPM"), 180),
        alpaca_burst=_parse_int(os.getenv("TERMINAL_ALPACA_BURST"), 20),
        finnhub_rpm=_parse_int(os.getenv("TERMINAL_FINNHUB_RPM"), 55),
        finnhub_burst=_parse_int(os.getenv("TERMINAL_FINNHUB_BURST"), 10),
        edgar_rpm=_parse_int(os.getenv("TERMINAL_EDGAR_RPM"), 8),
        edgar_burst=_parse_int(os.getenv("TERMINAL_EDGAR_BURST"), 4),
        fred_rpm=_parse_int(os.getenv("TERMINAL_FRED_RPM"), 60),
        fred_burst=_parse_int(os.getenv("TERMINAL_FRED_BURST"), 10),
        massive_rpm=_parse_int(os.getenv("TERMINAL_MASSIVE_RPM"), 5),
        massive_burst=_parse_int(os.getenv("TERMINAL_MASSIVE_BURST"), 5),
        alpaca_data_base_url=(os.getenv("ALPACA_DATA_BASE_URL") or "https://data.alpaca.markets").strip().rstrip("/"),
        alpaca_stream_base_url=(
            os.getenv("ALPACA_STREAM_BASE_URL") or "wss://stream.data.alpaca.markets"
        ).strip().rstrip("/"),
        massive_base_url=(os.getenv("MASSIVE_BASE_URL") or "https://api.massive.com").strip().rstrip("/"),
        deep_researcher_url=deep_researcher_url,
        deep_researcher_timeout=deep_researcher_timeout,
    )
