"""
tools/google_news_scraper.py
Oxylabs Google News Scraper integration with Google News RSS fallback,
financial ticker/catalyst extraction, and VADER sentiment scoring.

Adapted from https://github.com/oxylabs/google-news-scraper for institutional
equity research and Auto-Pilot due diligence:
1. Free Oxylabs topic-page HTML scraper (httpx + BeautifulSoup + optional Selenium
   consent cookies) with automatic Google News RSS fallback when Selenium/Chrome
   is unavailable or HTML markup changes.
2. Keyword/ticker-specific Google News RSS search for per-ticker due diligence.
3. Financial ticker extraction (filtering out common acronyms like CEO/SEC/FED),
   catalyst classification, and VADER sentiment scoring.
4. Persistent TTL file cache (journal/google_news_cache.json) so Auto-Pilot fast
   ticks remain sub-millisecond.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urljoin

import feedparser
import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings

try:
    from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
except Exception:  # pragma: no cover
    SentimentIntensityAnalyzer = None  # type: ignore


logger = logging.getLogger(__name__)

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_NEWS_CACHE_PATH = os.path.join(PROJECT_DIR, "journal", "google_news_cache.json")
DEFAULT_IN_NEWS_CACHE_PATH = os.path.join(PROJECT_DIR, "journal", "google_news_cache_in.json")

# Official Google News Topic IDs (from Oxylabs Google News Scraper guide)
GOOGLE_NEWS_TOPICS: Dict[str, str] = {
    "BUSINESS": "CAAqJggKIiBDQkFTRWdvSUwyMHZNRGx6TVdZU0FtVnVHZ0pWVXlnQVAB",
    "TECHNOLOGY": "CAAqJggKIiBDQkFTRWdvSUwyMHZNRGRqTVhZU0FtVnVHZ0pWVXlnQVAB",
    "WORLD": "CAAqJggKIiBDQkFTRWdvSUwyMHZNRGx1YlY4U0FtVnVHZ0pWVXlnQVAB",
    "US": "CAAqIggKIhxDQkFTRHdvSkwyMHZNRGxqTjNjd0VnSmxiaWdBUAE",
}

# Indian Financial News Channels (Direct RSS + Google News India Edition)
INDIAN_RSS_CHANNELS: Dict[str, str] = {
    "ET_MARKETS": "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
    "ET_STOCKS": "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms",
    "MONEYCONTROL_MARKETS": "https://www.moneycontrol.com/rss/marketreports.xml",
    "MONEYCONTROL_BUZZING": "https://www.moneycontrol.com/rss/buzzingstocks.xml",
    "LIVEMINT_MARKETS": "https://www.livemint.com/rss/markets",
    "BUSINESS_STANDARD_MARKETS": "https://www.business-standard.com/rss/markets-106.rss",
}

INDIAN_NEWS_QUERIES: Tuple[str, ...] = (
    "NSE Nifty Sensex stocks today",
    "Indian stock market RBI SEBI FII DII",
)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Connection": "keep-alive",
}

# Common uppercase acronyms that are NOT stock tickers
_NON_TICKER_STOPWORDS = {
    "AI", "AM", "AN", "AS", "AT", "BE", "BY", "DO", "GO", "HE", "IF", "IN", "IS", "IT",
    "ME", "MY", "NO", "OF", "ON", "OR", "SO", "TO", "UP", "US", "WE", "UK", "EU", "UN",
    "CEO", "CFO", "COO", "CTO", "CIO", "IPO", "SEC", "FED", "FOMC", "GDP", "CPI", "PPI",
    "PCE", "ETF", "ETFs", "USD", "EUR", "GBP", "JPY", "CNY", "BTC", "ETH", "EPS", "PE",
    "ROE", "ROA", "ROI", "YOY", "QOQ", "MOM", "FY", "Q1", "Q2", "Q3", "Q4", "NYSE",
    "NASDAQ", "DOW", "SP", "SPX", "VIX", "IRS", "DOJ", "FTC", "FDA", "FCC", "EPA",
    "NASA", "NATO", "OPEC", "IMF", "WTO", "WHO", "USA", "NYC", "LA", "DC", "TV", "PC",
    "EV", "EVS", "VR", "AR", "ML", "LLM", "API", "GPU", "CPU", "RAM", "SSD", "HBM",
    "M&A", "PR", "HR", "IT", "R&D", "B2B", "B2C", "SaaS", "ESG", "ATH", "ATL", "YTD",
    "NEWS", "LIVE", "NEW", "TOP", "BIG", "HOT", "HOW", "WHY", "WHAT", "WHEN", "WHO",
    "THE", "AND", "FOR", "ARE", "BUT", "NOT", "YOU", "ALL", "CAN", "HER", "WAS", "ONE",
    "OUR", "OUT", "DAY", "GET", "HAS", "HIM", "HIS", "MAN", "NOW", "OLD", "SEE", "TWO",
    "WAY", "MAY", "SAY", "SHE", "USE", "HER", "MANY", "THEN", "THEM", "THESE", "SOME",
    "HER", "WOULD", "MAKE", "LIKE", "TIME", "JUST", "KNOW", "TAKE", "INTO", "YEAR",
    "YOUR", "GOOD", "COULD", "THEM", "OTHER", "THAN", "LOOK", "ONLY", "COME", "ITS",
    "OVER", "THINK", "ALSO", "BACK", "AFTER", "WORK", "FIRST", "WELL", "EVEN", "WANT",
    "BECAUSE", "THESE", "GIVE", "MOST", "STOCK", "STOCKS", "MARKET", "MARKETS", "SHARE",
    "SHARES", "TRADE", "TRADING", "REPORT", "REPORTS", "SAYS", "SAID", "WILL", "WITH",
    "FROM", "THAT", "THIS", "HAVE", "BEEN", "MORE", "WERE", "THEY", "ABOUT", "HIGH",
    "LOW", "NEXT", "WEEK", "MONTH", "RATE", "RATES", "BANK", "BANKS", "TECH", "ENERGY",
}

# Company name -> ticker mapping for headline entity resolution
COMPANY_TO_TICKER: Dict[str, str] = {
    "APPLE": "AAPL",
    "MICROSOFT": "MSFT",
    "NVIDIA": "NVDA",
    "ALPHABET": "GOOGL",
    "GOOGLE": "GOOGL",
    "AMAZON": "AMZN",
    "META": "META",
    "FACEBOOK": "META",
    "TESLA": "TSLA",
    "BROADCOM": "AVGO",
    "TAIWAN SEMICONDUCTOR": "TSM",
    "TSMC": "TSM",
    "MICRON": "MU",
    "QUALCOMM": "QCOM",
    "PALANTIR": "PLTR",
    "CROWDSTRIKE": "CRWD",
    "SALESFORCE": "CRM",
    "NETFLIX": "NFLX",
    "ORACLE": "ORCL",
    "INTEL": "INTC",
    "AMD": "AMD",
    "JPMORGAN": "JPM",
    "GOLDMAN SACHS": "GS",
    "MORGAN STANLEY": "MS",
    "BERKSHIRE": "BRK.B",
    "BLACKROCK": "BLK",
    "COINBASE": "COIN",
    "MICROSTRATEGY": "MSTR",
    "ROBINHOOD": "HOOD",
    "SOFI": "SOFI",
    "ELI LILLY": "LLY",
    "UNITEDHEALTH": "UNH",
    "NOVO NORDISK": "NVO",
    "MODERNA": "MRNA",
    "EXXON": "XOM",
    "CHEVRON": "CVX",
    "BOEING": "BA",
    "LOCKHEED": "LMT",
    "RAYTHEON": "RTX",
    "CATERPILLAR": "CAT",
    "COSTCO": "COST",
    "WALMART": "WMT",
    "HOME DEPOT": "HD",
    "UBER": "UBER",
    "AIRBNB": "ABNB",
    "SHOPIFY": "SHOP",
    "RIVIAN": "RIVN",
    "APPLOVIN": "APP",
    "SNOWFLAKE": "SNOW",
    "SERVICENOW": "NOW",
    "ADOBE": "ADBE",
}

INDIAN_COMPANY_TO_TICKER: Dict[str, str] = {
    "RELIANCE INDUSTRIES": "RELIANCE.NS",
    "RELIANCE": "RELIANCE.NS",
    "TATA CONSULTANCY": "TCS.NS",
    "TCS": "TCS.NS",
    "INFOSYS": "INFY.NS",
    "HDFC BANK": "HDFCBANK.NS",
    "ICICI BANK": "ICICIBANK.NS",
    "STATE BANK OF INDIA": "SBIN.NS",
    "SBI": "SBIN.NS",
    "BHARTI AIRTEL": "BHARTIARTL.NS",
    "AIRTEL": "BHARTIARTL.NS",
    "LARSEN & TOUBRO": "LT.NS",
    "LARSEN AND TOUBRO": "LT.NS",
    "L&T": "LT.NS",
    "ITC": "ITC.NS",
    "HINDUSTAN UNILEVER": "HINDUNILVR.NS",
    "HUL": "HINDUNILVR.NS",
    "AXIS BANK": "AXISBANK.NS",
    "KOTAK MAHINDRA": "KOTAKBANK.NS",
    "KOTAK BANK": "KOTAKBANK.NS",
    "BAJAJ FINANCE": "BAJFINANCE.NS",
    "BAJAJ FINSERV": "BAJAJFINSV.NS",
    "MARUTI SUZUKI": "MARUTI.NS",
    "MARUTI": "MARUTI.NS",
    "MAHINDRA & MAHINDRA": "M&M.NS",
    "MAHINDRA": "M&M.NS",
    "SUN PHARMA": "SUNPHARMA.NS",
    "TITAN": "TITAN.NS",
    "NTPC": "NTPC.NS",
    "POWER GRID": "POWERGRID.NS",
    "POWERGRID": "POWERGRID.NS",
    "TATA STEEL": "TATASTEEL.NS",
    "JSW STEEL": "JSWSTEEL.NS",
    "TATA MOTORS": "TATAMOTORS.NS",
    "WIPRO": "WIPRO.NS",
    "HCL TECH": "HCLTECH.NS",
    "HCLTECH": "HCLTECH.NS",
    "TECH MAHINDRA": "TECHM.NS",
    "ADANI ENTERPRISES": "ADANIENT.NS",
    "ADANI PORTS": "ADANIPORTS.NS",
    "HINDUSTAN AERONAUTICS": "HAL.NS",
    "HAL": "HAL.NS",
    "BHARAT ELECTRONICS": "BEL.NS",
    "BEL": "BEL.NS",
    "TRENT": "TRENT.NS",
    "ULTRATECH CEMENT": "ULTRACEMCO.NS",
    "ASIAN PAINTS": "ASIANPAINT.NS",
    "COAL INDIA": "COALINDIA.NS",
    "ONGC": "ONGC.NS",
    "BPCL": "BPCL.NS",
    "CIPLA": "CIPLA.NS",
    "DR REDDY": "DRREDDY.NS",
    "ZOMATO": "ETERNAL.NS",
    "ETERNAL": "ETERNAL.NS",
    "NIFTY": "^NSEI",
    "NIFTY 50": "^NSEI",
    "BANK NIFTY": "^NSEBANK",
    "SENSEX": "^BSESN",
}

CATALYST_PATTERNS: Dict[str, re.Pattern[str]] = {
    "EARNINGS": re.compile(r"\b(earnings|eps|revenue|quarterly|q1|q2|q3|q4|beat|miss|results|pat|ebitda)\b", re.I),
    "GUIDANCE": re.compile(r"\b(guidance|outlook|forecast|raises|cuts|lowers|warns|order book|order win|bagged)\b", re.I),
    "M&A": re.compile(r"\b(acquire|acquisition|merger|buyout|takeover|deal|demerger)\b", re.I),
    "REGULATORY": re.compile(r"\b(sec|doj|ftc|fda|sebi|rbi|antitrust|tariff|ban|probe|investigation|fine)\b", re.I),
    "LITIGATION_RISK": re.compile(r"\b(lawsuit|sued|fraud|recall|default|bankruptcy|layoffs|lower circuit)\b", re.I),
    "AI_PRODUCT": re.compile(r"\b(ai|chip|blackwell|gpu|datacenter|cloud|launch|breakthrough|contract)\b", re.I),
    "ANALYST_RATING": re.compile(r"\b(upgrade|downgrade|price target|outperform|overweight|underweight|buy rating|accumulate)\b", re.I),
    "MACRO": re.compile(r"\b(fed|fomc|rbi|mpc|repo rate|inflation|cpi|jobs|payroll|interest rate|treasury|yield|rupee|inr)\b", re.I),
    "FII_DII_FLOWS": re.compile(r"\b(fii|fpi|dii|block deal|bulk deal|sip inflow|mutual fund)\b", re.I),
    "DIVIDEND_BUYBACK": re.compile(r"\b(dividend|buyback|bonus issue|stock split|rights issue)\b", re.I),
}

_VADER_LOCK = threading.Lock()
_VADER_INSTANCE: Optional[Any] = None


def _get_vader() -> Optional[Any]:
    global _VADER_INSTANCE
    if SentimentIntensityAnalyzer is None:
        return None
    with _VADER_LOCK:
        if _VADER_INSTANCE is None:
            analyzer = SentimentIntensityAnalyzer()
            analyzer.lexicon.update({
                "beat": 2.4,
                "beats": 2.4,
                "surge": 2.5,
                "surges": 2.5,
                "soar": 2.6,
                "soars": 2.6,
                "rally": 2.2,
                "breakthrough": 2.5,
                "upgrade": 2.2,
                "outperform": 2.0,
                "raises": 1.8,
                "record": 1.6,
                "bullish": 2.2,
                "plunge": -2.7,
                "plunges": -2.7,
                "crash": -2.9,
                "miss": -2.2,
                "misses": -2.2,
                "downgrade": -2.4,
                "lawsuit": -2.3,
                "probe": -2.0,
                "investigation": -2.2,
                "recall": -2.1,
                "bankruptcy": -3.2,
                "cuts": -1.8,
                "warns": -2.0,
                "layoffs": -1.9,
                "bearish": -2.2,
                "bagged": 2.0,
                "allotment": 1.3,
                "buyback": 1.8,
                "demerger": 1.6,
                "upper circuit": 2.5,
                "lower circuit": -2.6,
                "fii buying": 2.1,
                "fii selling": -2.1,
                "sebi probe": -2.4,
            })
            _VADER_INSTANCE = analyzer
        return _VADER_INSTANCE


class GoogleNewsScraperSettings(BaseSettings):
    """Settings class for Google News Scraper (compatible with oxylabs/google-news-scraper)."""

    url: str = "https://news.google.com/"

    def get_url_for_topic(self, topic_id: str, region: str = "US") -> str:
        if str(region or "US").strip().upper() == "IN":
            return urljoin(self.url, f"topics/{topic_id}?hl=en-IN&gl=IN&ceid=IN%3Aen")
        return urljoin(self.url, f"topics/{topic_id}?hl=en-US&gl=US&ceid=US%3Aen")

    def get_rss_url_for_topic(self, topic_id: str, region: str = "US") -> str:
        if str(region or "US").strip().upper() == "IN":
            return urljoin(self.url, f"rss/topics/{topic_id}?hl=en-IN&gl=IN&ceid=IN:en")
        return urljoin(self.url, f"rss/topics/{topic_id}?hl=en-US&gl=US&ceid=US:en")

    def get_rss_url_for_query(self, query: str, region: str = "US") -> str:
        if str(region or "US").strip().upper() == "IN":
            return urljoin(self.url, f"rss/search?q={quote_plus(query)}&hl=en-IN&gl=IN&ceid=IN:en")
        return urljoin(self.url, f"rss/search?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en")


google_news_scraper_settings = GoogleNewsScraperSettings()


class Article(BaseModel):
    """Structured Google News article model."""

    title: Optional[str] = None
    url: Optional[str] = None
    source: Optional[str] = None
    published_at: Optional[str] = None
    topic: Optional[str] = None
    scrape_method: str = "oxylabs_html"
    sentiment_score: float = 0.0
    tickers: List[str] = Field(default_factory=list)
    catalysts: List[str] = Field(default_factory=list)


class GoogleNewsConnectionError(Exception):
    """Unable to establish connection with Google News."""


class GoogleNewsGetHTMLError(Exception):
    """Unable to retrieve HTML content from Google News."""


class GoogleNewsCookieRetriever:
    """
    Retrieves consent cookies for Google News using Selenium when available.
    Gracefully returns None if selenium/webdriver-manager/Chrome is unavailable.
    """

    def __init__(self, log: Optional[logging.Logger] = None) -> None:
        self._logger = log or logger
        self._consent_button_xpath = (
            "/html/body/c-wiz/div/div/div/div[2]/div[1]/div[3]/div[1]/div[1]/form[2]/div/div/button/span"
        )

    def _init_chrome_driver(self) -> Any:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.chrome.service import Service
        from webdriver_manager.chrome import ChromeDriverManager

        chrome_options = Options()
        chrome_options.add_argument("--headless=new")
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-dev-shm-usage")
        service = Service(ChromeDriverManager().install())
        return webdriver.Chrome(service=service, options=chrome_options)

    def get_consent_cookies(self) -> Optional[Dict[str, str]]:
        try:
            from selenium.webdriver.common.by import By
        except ImportError:
            self._logger.debug("Selenium not installed; skipping browser consent cookie retrieval.")
            return None

        driver = None
        try:
            driver = self._init_chrome_driver()
            driver.set_page_load_timeout(12)
            driver.get(google_news_scraper_settings.url)
            try:
                consent_button = driver.find_element(By.XPATH, self._consent_button_xpath)
                consent_button.click()
                time.sleep(3)
            except Exception:
                # Non-EU IPs often don't show the consent wall
                pass

            cookies = driver.get_cookies()
            socs_cookie = next((c for c in cookies if c.get("name") == "SOCS"), None)
            if socs_cookie and socs_cookie.get("value"):
                return {"SOCS": str(socs_cookie["value"])}
            return None
        except Exception as exc:
            self._logger.debug("Selenium cookie retrieval failed (%s); falling back.", exc)
            return None
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass


class GoogleNewsHTMLParser:
    """Parses Google News topic-page HTML content into Article objects."""

    def _parse_article(self, article: BeautifulSoup, topic: Optional[str] = None) -> Optional[Article]:
        title_el = article.find("a", {"class": "gPFEn"}) or article.find("a", {"class": "JtKRv"})
        if not title_el:
            # Fallback: find first anchor with meaningful headline text
            for cand in article.find_all("a", href=True):
                txt = cand.get_text(strip=True)
                if len(txt) >= 18:
                    title_el = cand
                    break

        title_text = title_el.get_text(strip=True) if title_el else None
        href = title_el.get("href") if title_el else None
        url = urljoin(google_news_scraper_settings.url, href) if href else None
        if not title_text and not url:
            return None

        source_el = article.find("div", {"class": "vr1PYe"})
        source_text = source_el.get_text(strip=True) if source_el else None
        time_el = article.find("time")
        pub_at = time_el.get("datetime") if time_el and time_el.has_attr("datetime") else None

        return enrich_article(
            Article(
                title=title_text,
                url=url,
                source=source_text,
                published_at=pub_at,
                topic=topic,
                scrape_method="oxylabs_html",
            )
        )

    def parse(self, html: str, topic: Optional[str] = None) -> List[Article]:
        head = (html or "").lstrip()[:200].lower()
        if head.startswith("<?xml") or "<rss" in head or "<feed" in head:
            return []
        soup = BeautifulSoup(html, "html.parser")
        containers = soup.find_all("c-wiz", {"class": "PO9Zff Ccj79 kUVvS"})
        if not containers:
            containers = soup.find_all("article")

        out: List[Article] = []
        seen_titles: set[str] = set()
        for node in containers:
            parsed = self._parse_article(node, topic=topic)
            if parsed and parsed.title and parsed.title not in seen_titles:
                seen_titles.add(parsed.title)
                out.append(parsed)
        return out


def extract_tickers_from_text(
    text: str,
    known_universe: Optional[set[str]] = None,
    region: str = "US",
) -> List[str]:
    """
    Extract likely stock ticker symbols from a news headline/snippet.
    Supports both US tickers (`$NVDA`, `NASDAQ: AAPL`) and Indian NSE/BSE tickers
    (`NSE:INFY`, `Reliance Industries` -> `RELIANCE.NS`, `TCS.NS`).
    """
    if not text:
        return []

    found: List[str] = []
    upper_text = text.upper()
    eff_region = str(region or "US").strip().upper()
    if eff_region != "IN" and known_universe and any(str(s).upper().endswith((".NS", ".BO")) for s in known_universe):
        eff_region = "IN"

    if eff_region == "IN":
        for m in re.finditer(r"\b(NSE|BSE)\s*:\s*([A-Z0-9&-]{2,15})\b", upper_text):
            exch, sym = m.group(1), m.group(2)
            if sym not in _NON_TICKER_STOPWORDS:
                found.append(f"{sym}.BO" if exch == "BSE" else f"{sym}.NS")

        for company, sym in INDIAN_COMPANY_TO_TICKER.items():
            if re.search(rf"\b{re.escape(company)}\b", upper_text):
                found.append(sym)

        if known_universe:
            bare_to_full: Dict[str, str] = {}
            for u in known_universe:
                su = str(u).strip().upper()
                bare = su[:-3] if su.endswith((".NS", ".BO")) else su
                bare_to_full.setdefault(bare, su)
            for tok in re.findall(r"\b([A-Z]{2,15})\b", text):
                if tok in bare_to_full and tok not in _NON_TICKER_STOPWORDS:
                    found.append(bare_to_full[tok])
        return list(dict.fromkeys(found))

    # 1. Explicit cashtags ($NVDA) or exchange tags (NASDAQ: AAPL, NYSE: JPM)
    for m in re.finditer(r"(?:\$|(?:\b(?:NASDAQ|NYSE|AMEX)\s*:\s*))([A-Z]{1,5})\b", upper_text):
        sym = m.group(1)
        if sym not in _NON_TICKER_STOPWORDS and sym.isalpha():
            found.append(sym)

    # 2. Parenthesized tickers like "Apple (AAPL)"
    for m in re.finditer(r"\(([A-Z]{1,5})\)", text):
        sym = m.group(1)
        if sym not in _NON_TICKER_STOPWORDS and sym.isalpha():
            found.append(sym)

    # 3. Known company names -> ticker (preserve share-class suffix as Yahoo-safe hyphen, e.g. BRK.B -> BRK-B)
    for company, sym in COMPANY_TO_TICKER.items():
        if re.search(rf"\b{re.escape(company)}\b", upper_text):
            clean_sym = sym.replace(".", "-") if "." in sym else sym
            if re.fullmatch(r"[A-Z]{1,5}(?:-[A-Z])?", clean_sym):
                found.append(clean_sym)

    # 4. Known universe symbols appearing as standalone uppercase tokens in original text
    if known_universe:
        for tok in re.findall(r"\b([A-Z]{2,5})\b", text):
            if tok in known_universe and tok not in _NON_TICKER_STOPWORDS:
                found.append(tok)

    # Normalize bare "BRK" (from headlines like "$BRK" or "(BRK)") to Yahoo-valid "BRK-B"
    normalized = ["BRK-B" if sym == "BRK" else sym for sym in found]
    return list(dict.fromkeys(normalized))


def classify_catalysts(text: str) -> List[str]:
    """Tag news headlines with institutional catalyst categories."""
    if not text:
        return []
    return [tag for tag, pat in CATALYST_PATTERNS.items() if pat.search(text)]


def score_headline_sentiment(text: str) -> float:
    """Return VADER compound sentiment in [-1.0, +1.0]."""
    if not text:
        return 0.0
    vader = _get_vader()
    if vader is None:
        return 0.0
    return round(float(vader.polarity_scores(text).get("compound", 0.0)), 4)


def enrich_article(
    article: Article,
    known_universe: Optional[set[str]] = None,
    region: str = "US",
) -> Article:
    """Attach sentiment score, extracted tickers, and catalyst tags to an Article."""
    text = article.title or ""
    article.sentiment_score = score_headline_sentiment(text)
    article.tickers = extract_tickers_from_text(text, known_universe=known_universe, region=region)
    article.catalysts = classify_catalysts(text)
    return article


class GoogleNewsScraper:
    """
    Oxylabs Google News Scraper with automatic Google News RSS fallback.

    Usage:
        scraper = GoogleNewsScraper()
        articles = scraper.scrape_topic("BUSINESS", max_articles=25)
        ticker_news = scraper.scrape_query("NVDA stock", max_articles=8)
    """

    def __init__(
        self,
        output_file: Optional[str] = None,
        use_selenium_cookies: bool = False,
        timeout: float = 10.0,
        log: Optional[logging.Logger] = None,
    ) -> None:
        self._output_file = output_file
        self._use_selenium_cookies = use_selenium_cookies
        self._timeout = float(timeout)
        self._logger = log or logger
        self._headers = dict(DEFAULT_HEADERS)
        self._parser = GoogleNewsHTMLParser()
        self._cookie_retriever = GoogleNewsCookieRetriever(log=self._logger)

    def _parse_rss_xml(
        self,
        xml_text: str,
        topic: Optional[str] = None,
        scrape_method: str = "google_news_rss",
        max_articles: int = 30,
        known_universe: Optional[set[str]] = None,
        region: str = "US",
        default_source: Optional[str] = None,
    ) -> List[Article]:
        feed = feedparser.parse(xml_text)
        articles: List[Article] = []
        seen_titles: set[str] = set()
        for entry in (feed.entries or [])[:max_articles]:
            raw_title = str(entry.get("title") or "").strip()
            if not raw_title or raw_title in seen_titles:
                continue
            seen_titles.add(raw_title)

            source_name = default_source
            src_obj = entry.get("source")
            if isinstance(src_obj, dict) and src_obj.get("title"):
                source_name = src_obj.get("title")
            elif " - " in raw_title and not default_source:
                parts = raw_title.rsplit(" - ", 1)
                if len(parts) == 2 and len(parts[1]) <= 40:
                    raw_title, source_name = parts[0].strip(), parts[1].strip()

            art = Article(
                title=raw_title,
                url=str(entry.get("link") or "").strip() or None,
                source=source_name,
                published_at=str(entry.get("published") or "").strip() or None,
                topic=topic,
                scrape_method=scrape_method,
            )
            articles.append(enrich_article(art, known_universe=known_universe, region=region))
        return articles

    def scrape_topic(
        self,
        topic_or_id: str = "BUSINESS",
        max_articles: int = 25,
        known_universe: Optional[set[str]] = None,
        region: str = "US",
    ) -> List[Article]:
        """
        Scrape Google News for a topic name (e.g. 'BUSINESS', 'TECHNOLOGY') or raw topic ID.
        Tries Oxylabs HTML topic scraping first, then falls back to Google News Topic RSS.
        """
        key = str(topic_or_id or "BUSINESS").strip()
        topic_id = GOOGLE_NEWS_TOPICS.get(key.upper(), key)
        topic_label = key.upper() if key.upper() in GOOGLE_NEWS_TOPICS else "TOPIC"
        eff_region = str(region or "US").strip().upper()

        cookies: Dict[str, str] = {"CONSENT": "YES+cb.20210720-07-p0.en+FX+410"}
        if self._use_selenium_cookies:
            sel_cookies = self._cookie_retriever.get_consent_cookies()
            if sel_cookies:
                cookies.update(sel_cookies)

        articles: List[Article] = []
        html_url = google_news_scraper_settings.get_url_for_topic(topic_id, region=eff_region)
        try:
            with httpx.Client(timeout=self._timeout, follow_redirects=True, headers=self._headers) as client:
                resp = client.get(html_url, cookies=cookies)
                if resp.status_code == 200 and resp.text:
                    articles = self._parser.parse(resp.text, topic=topic_label)
                    if known_universe or eff_region == "IN":
                        articles = [enrich_article(a, known_universe=known_universe, region=eff_region) for a in articles]
        except Exception as exc:
            self._logger.debug("Oxylabs HTML topic scrape failed (%s); using RSS fallback.", exc)

        if not articles:
            rss_url = google_news_scraper_settings.get_rss_url_for_topic(topic_id, region=eff_region)
            try:
                with httpx.Client(timeout=self._timeout, follow_redirects=True, headers=self._headers) as client:
                    rss_resp = client.get(rss_url)
                    if rss_resp.status_code == 200 and rss_resp.text:
                        articles = self._parse_rss_xml(
                            rss_resp.text,
                            topic=topic_label,
                            scrape_method="google_news_rss_fallback",
                            max_articles=max_articles,
                            known_universe=known_universe,
                            region=eff_region,
                        )
            except Exception as exc:
                self._logger.warning("Google News RSS topic fallback failed for %s: %s", topic_label, exc)

        out = articles[:max_articles]
        if self._output_file and out:
            self._save_to_csv(out)
        return out

    def scrape_query(
        self,
        query: str,
        max_articles: int = 8,
        known_universe: Optional[set[str]] = None,
        region: str = "US",
    ) -> List[Article]:
        """Scrape Google News RSS search for a specific ticker or company query."""
        q = str(query or "").strip()
        if not q:
            return []
        eff_region = str(region or "US").strip().upper()
        rss_url = google_news_scraper_settings.get_rss_url_for_query(q, region=eff_region)
        try:
            with httpx.Client(timeout=self._timeout, follow_redirects=True, headers=self._headers) as client:
                resp = client.get(rss_url)
                if resp.status_code == 200 and resp.text:
                    return self._parse_rss_xml(
                        resp.text,
                        topic=f"QUERY:{q}",
                        scrape_method="google_news_rss_search",
                        max_articles=max_articles,
                        known_universe=known_universe,
                        region=eff_region,
                    )
        except Exception as exc:
            self._logger.warning("Google News RSS search failed for '%s': %s", q, exc)
        return []

    def scrape_indian_channels(
        self,
        channels: Optional[Dict[str, str]] = None,
        max_per_channel: int = 10,
        known_universe: Optional[set[str]] = None,
    ) -> List[Article]:
        """Scrape curated Indian financial news RSS channels (ET, Moneycontrol, LiveMint, Business Standard)."""
        feed_map = channels or INDIAN_RSS_CHANNELS
        all_articles: List[Article] = []
        seen_titles: set[str] = set()
        try:
            with httpx.Client(timeout=self._timeout, follow_redirects=True, headers=self._headers) as client:
                for channel_name, feed_url in feed_map.items():
                    try:
                        resp = client.get(feed_url)
                        if resp.status_code == 200 and resp.text:
                            parsed = self._parse_rss_xml(
                                resp.text,
                                topic=channel_name,
                                scrape_method="indian_rss_channel",
                                max_articles=max_per_channel,
                                known_universe=known_universe,
                                region="IN",
                                default_source=channel_name.replace("_", " ").title(),
                            )
                            for art in parsed:
                                if art.title and art.title not in seen_titles:
                                    seen_titles.add(art.title)
                                    all_articles.append(art)
                    except Exception as exc:
                        self._logger.debug("Indian RSS channel %s skipped: %s", channel_name, exc)
        except Exception as exc:
            self._logger.debug("Indian RSS channels fetch failed: %s", exc)
        return all_articles

    def _save_to_csv(self, articles: List[Article]) -> None:
        if not self._output_file:
            return
        import pandas as pd

        df = pd.DataFrame([a.model_dump() for a in articles])
        df.to_csv(self._output_file, index=False)


def _load_news_cache(cache_path: str = DEFAULT_NEWS_CACHE_PATH) -> Dict[str, Any]:
    if os.path.isfile(cache_path):
        for attempt in range(4):
            try:
                with open(cache_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        return data
                break
            except (PermissionError, OSError):
                if attempt < 3:
                    time.sleep(0.02 * (attempt + 1))
            except Exception:
                break
    return {"updated_ts": 0.0, "articles": [], "ticker_signals": {}}


def _save_news_cache(payload: Dict[str, Any], cache_path: str = DEFAULT_NEWS_CACHE_PATH) -> None:
    target_path = os.path.normpath(os.path.abspath(str(cache_path)))
    parent = os.path.dirname(target_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{target_path}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, default=str)
            f.flush()
            os.fsync(f.fileno())
        last_err: Optional[Exception] = None
        for attempt in range(8):
            try:
                os.replace(tmp_path, target_path)
                return
            except (PermissionError, OSError) as exc:
                last_err = exc
                if attempt < 7:
                    time.sleep(min(0.12, 0.02 * (attempt + 1)))
        if last_err is not None:
            raise last_err
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def aggregate_ticker_news_signals(articles: List[Article]) -> Dict[str, Dict[str, Any]]:
    """Aggregate per-ticker sentiment, article count, catalysts, and top headlines."""
    by_sym: Dict[str, List[Article]] = {}
    for art in articles:
        for sym in art.tickers:
            by_sym.setdefault(sym.upper(), []).append(art)

    signals: Dict[str, Dict[str, Any]] = {}
    for sym, arts in by_sym.items():
        scores = [float(a.sentiment_score) for a in arts]
        avg_sent = round(sum(scores) / len(scores), 4) if scores else 0.0
        catalysts = sorted({c for a in arts for c in a.catalysts})
        headlines = [a.title for a in arts[:4] if a.title]
        if avg_sent >= 0.20:
            bias_label = "BULLISH_NEWS"
        elif avg_sent <= -0.20:
            bias_label = "BEARISH_NEWS"
        else:
            bias_label = "NEUTRAL_NEWS"

        signals[sym] = {
            "ticker": sym,
            "news_count": len(arts),
            "news_sentiment": avg_sent,
            "news_bias": bias_label,
            "catalysts": catalysts,
            "headlines": headlines,
            "sources": list(dict.fromkeys([a.source for a in arts if a.source]))[:4],
        }
    return signals


def get_cached_market_news_intel(
    topics: Tuple[str, ...] = ("BUSINESS", "TECHNOLOGY"),
    known_universe: Optional[set[str]] = None,
    ttl_seconds: float = 900.0,
    cache_path: Optional[str] = None,
    force_refresh: bool = False,
    region: str = "US",
) -> Dict[str, Any]:
    """
    Fetch and cache Google News + regional RSS channel intelligence.
    When `region="IN"`, aggregates Indian financial news channels (Economic Times,
    Moneycontrol, LiveMint, Business Standard) plus Google News India (`gl=IN`).
    """
    eff_region = str(region or "US").strip().upper()
    eff_cache = cache_path or (DEFAULT_IN_NEWS_CACHE_PATH if eff_region == "IN" else DEFAULT_NEWS_CACHE_PATH)
    cached = _load_news_cache(eff_cache)
    age = time.time() - float(cached.get("updated_ts", 0.0) or 0.0)
    if not force_refresh and age < ttl_seconds and cached.get("articles"):
        return cached

    scraper = GoogleNewsScraper()
    all_articles: List[Article] = []
    seen_titles: set[str] = set()

    if eff_region == "IN":
        for art in scraper.scrape_indian_channels(max_per_channel=10, known_universe=known_universe):
            if art.title and art.title not in seen_titles:
                seen_titles.add(art.title)
                all_articles.append(art)
        for q in INDIAN_NEWS_QUERIES:
            for art in scraper.scrape_query(q, max_articles=12, known_universe=known_universe, region="IN"):
                if art.title and art.title not in seen_titles:
                    seen_titles.add(art.title)
                    all_articles.append(art)
        for t in topics:
            for art in scraper.scrape_topic(t, max_articles=15, known_universe=known_universe, region="IN"):
                if art.title and art.title not in seen_titles:
                    seen_titles.add(art.title)
                    all_articles.append(art)
    else:
        for t in topics:
            for art in scraper.scrape_topic(t, max_articles=25, known_universe=known_universe, region="US"):
                if art.title and art.title not in seen_titles:
                    seen_titles.add(art.title)
                    all_articles.append(art)

    ticker_signals = aggregate_ticker_news_signals(all_articles)
    payload = {
        "updated_ts": time.time(),
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "region": eff_region,
        "topics": list(topics),
        "article_count": len(all_articles),
        "discovered_tickers": sorted(ticker_signals.keys()),
        "ticker_signals": ticker_signals,
        "articles": [a.model_dump() for a in all_articles[:60]],
    }
    if all_articles:
        _save_news_cache(payload, eff_cache)
    return payload


def fetch_ticker_due_diligence_news(
    ticker: str,
    max_articles: int = 5,
    cached_intel: Optional[Dict[str, Any]] = None,
    region: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Retrieve targeted Google News headlines + sentiment + catalysts for a single ticker
    to support AI Committee due diligence (never blindly trading on headlines alone).
    """
    sym = str(ticker or "").strip().upper()
    if not sym:
        return {"ticker": "", "news_count": 0, "news_sentiment": 0.0, "news_bias": "NEUTRAL_NEWS", "catalysts": [], "headlines": []}

    eff_region = (region or ("IN" if sym.endswith((".NS", ".BO")) or sym.startswith(("NSE:", "BSE:")) else "US")).strip().upper()

    # Reuse topic cache if already rich enough
    if cached_intel:
        sig = (cached_intel.get("ticker_signals") or {}).get(sym)
        if sig and int(sig.get("news_count", 0)) >= 2:
            return sig

    scraper = GoogleNewsScraper()
    q_base = sym[:-3] if sym.endswith((".NS", ".BO")) else sym
    q_text = f"{q_base} NSE stock India" if eff_region == "IN" else f"{sym} stock"
    arts = scraper.scrape_query(q_text, max_articles=max_articles, known_universe={sym}, region=eff_region)
    if not arts:
        return {"ticker": sym, "news_count": 0, "news_sentiment": 0.0, "news_bias": "NEUTRAL_NEWS", "catalysts": [], "headlines": []}

    for a in arts:
        if sym not in a.tickers:
            a.tickers.append(sym)
    agg = aggregate_ticker_news_signals(arts)
    return agg.get(sym, {"ticker": sym, "news_count": 0, "news_sentiment": 0.0, "news_bias": "NEUTRAL_NEWS", "catalysts": [], "headlines": []})
