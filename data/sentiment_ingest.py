"""
data/sentiment_ingest.py - 100% Free Multi-Source Parallel Sentiment & News Ingestion
Sources (per-source isolated with asyncio.gather + ThreadPoolExecutor + 6h SQLite cache):
  1. Free X (Twitter) via twifork/twikit (Dual-Lens: FinTwit Specialists + Retail Cashtag Stream)
     -> gracefully degrades with UI warning banner if cookies missing/expired/rate-limited.
  2. Always-on Reddit public JSON endpoints (r/investing, r/stocks, r/SecurityAnalysis, r/wallstreetbets).
  3. Always-on Google News RSS + yfinance ticker news (+ optional Finnhub & Marketaux if keys set).
  4. Persistent SQLite history table (`data/sentiment_cache.db`, optional Supabase sync) for 7-day velocity & charts.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

import feedparser
import httpx
import yfinance as yf
from pydantic import BaseModel, Field

from data.storage import DEFAULT_DB_PATH, get_storage

try:
    from dotenv import load_dotenv
    load_dotenv(override=False)
except Exception:
    pass


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SPECIALISTS_CONFIG_PATH = PROJECT_ROOT / "config" / "fintwit_specialists.json"
CACHE_TTL_HOURS = 6
CACHE_TTL_SECONDS = CACHE_TTL_HOURS * 3600  # 6 hours

REDDIT_SUBREDDITS = ["investing", "stocks", "SecurityAnalysis", "wallstreetbets"]
USER_AGENT = "FinanceResearchConvictionAgent/1.0 (+https://github.com/meetbansal3000/Finance-research-agents-tool-kit)"

_SPAM_REGEX = re.compile(
    r"(free\s+airdrop|guaranteed\s+returns?|dm\s+me\s+for|whatsapp\s+signal|"
    r"join\s+my\s+discord|100x\s+gem|pump\s+alert|crypto\s+giveaway|signal\s+group)",
    re.IGNORECASE,
)


class SocialPost(BaseModel):
    """Unified schema for X posts, Reddit threads, and news articles."""

    id: str
    source: str  # x_specialist, x_retail, reddit, google_news, yfinance_news, finnhub, marketaux
    author: str
    handle_or_outlet: str
    text: str
    url: str = ""
    published_at: str = ""
    likes: int = 0
    reposts: int = 0
    comments: int = 0
    engagement_score: float = 0.0
    is_specialist: bool = False


class SourceStatus(BaseModel):
    """Per-source health report so one failure never halts ingestion."""

    source: str
    ok: bool
    count: int = 0
    warning: Optional[str] = None


class IngestionBundle(BaseModel):
    """Complete multi-source ingestion payload returned from SQLite cache or live parallel fetch."""

    ticker: str
    company_name: str
    fetched_at: str
    cache_hit: bool = False
    current_price: Optional[float] = None
    posts: List[SocialPost] = Field(default_factory=list)
    source_statuses: List[SourceStatus] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


def _get_secret(key: str) -> str:
    """Resolve credential from os.environ first, then optional st.secrets."""
    val = os.environ.get(key, "").strip()
    if val:
        return val
    try:
        import streamlit as st
        if key in st.secrets:
            return str(st.secrets[key] or "").strip()
    except Exception:
        pass
    return ""


def load_specialist_handles(custom_handles: Optional[List[str]] = None) -> List[str]:
    """Load vetted FinTwit handles from config/fintwit_specialists.json plus UI overrides."""
    handles: List[str] = []
    if SPECIALISTS_CONFIG_PATH.exists():
        try:
            with open(SPECIALISTS_CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            for item in cfg.get("handles", []):
                h = (item.get("handle") if isinstance(item, dict) else str(item)).strip().lstrip("@")
                if h and h not in handles:
                    handles.append(h)
        except Exception:
            pass

    if custom_handles:
        for raw in custom_handles:
            h = str(raw or "").strip().lstrip("@")
            if h and h not in handles:
                handles.append(h)
    return handles


def _is_spam_or_noise(text: str) -> bool:
    """Filter promo bots, airdrop spam, retweets, and multi-ticker cashtag stuffing."""
    clean = (text or "").strip()
    if len(clean) < 20:
        return True
    if clean.startswith("RT @"):
        return True
    if _SPAM_REGEX.search(clean):
        return True
    cashtags = re.findall(r"\$[A-Z]{1,5}\b", clean.upper())
    if len(set(cashtags)) >= 6:
        return True
    return False


# -----------------------------------------------------------------------------
# Unified Cache & Historical Snapshot Tracking via get_storage()
# -----------------------------------------------------------------------------
def get_cached_bundle(
    cache_key: str,
    db_path: Path = DEFAULT_DB_PATH,
    ttl_seconds: int = CACHE_TTL_SECONDS,
) -> Optional[IngestionBundle]:
    """Return cached IngestionBundle if fresh within TTL hours via `get_storage()`."""
    try:
        ttl_hours = max(1, int(round(ttl_seconds / 3600.0))) if ttl_seconds > 0 else 0
        payload = get_storage(db_path=db_path).get_cached_sentiment(cache_key, ttl_hours=ttl_hours)
        if not payload:
            return None
        bundle = IngestionBundle.model_validate(payload)
        bundle.cache_hit = True
        return bundle
    except Exception:
        return None


def save_cached_bundle(
    cache_key: str,
    bundle: IngestionBundle,
    db_path: Path = DEFAULT_DB_PATH,
) -> None:
    """Persist IngestionBundle into unified 6h storage cache."""
    try:
        get_storage(db_path=db_path).set_cached_sentiment(
            cache_key=cache_key,
            ticker=bundle.ticker,
            payload=bundle.model_dump(mode="json"),
        )
    except Exception:
        pass


def record_sentiment_snapshot(
    ticker: str,
    price: Optional[float],
    retail_sentiment: float,
    specialist_sentiment: float,
    post_volume: int,
    snapshot_date: Optional[str] = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> None:
    """
    Record daily `(date, ticker, price, retail_sentiment, specialist_sentiment, post_volume)`
    snapshot via `get_storage()` to track 7-day sentiment velocity cleanly.
    """
    sym = (ticker or "").strip().upper()
    day_str = snapshot_date or datetime.date.today().isoformat()
    try:
        get_storage(db_path=db_path).upsert_sentiment_snapshot(
            ticker=sym,
            snapshot_date=day_str,
            price=price,
            retail=float(retail_sentiment),
            specialist=float(specialist_sentiment),
            volume=int(post_volume),
        )
    except Exception:
        pass


def get_cached_report_json(
    ticker: str,
    db_path: Path = DEFAULT_DB_PATH,
    ttl_seconds: int = CACHE_TTL_SECONDS,
) -> Optional[str]:
    """Return cached serialized ConvictionReport JSON string if fresh within TTL."""
    sym = (ticker or "").strip().upper()
    cache_key = f"report::{sym}"
    try:
        ttl_hours = max(1, int(round(ttl_seconds / 3600.0))) if ttl_seconds > 0 else 0
        payload = get_storage(db_path=db_path).get_cached_sentiment(cache_key, ttl_hours=ttl_hours)
        if not payload:
            return None
        return json.dumps(payload)
    except Exception:
        return None


def save_cached_report_json(
    ticker: str,
    report_json: str,
    fetched_at: Optional[str] = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> None:
    """Persist serialized ConvictionReport JSON into unified 6h storage cache."""
    sym = (ticker or "").strip().upper()
    cache_key = f"report::{sym}"
    try:
        payload = json.loads(report_json)
        if not isinstance(payload, dict):
            payload = {"raw": report_json}
        if fetched_at:
            payload.setdefault("generated_at", fetched_at)
        get_storage(db_path=db_path).set_cached_sentiment(
            cache_key=cache_key,
            ticker=sym,
            payload=payload,
        )
    except Exception:
        pass


def get_sentiment_history(
    ticker: str,
    limit: int = 30,
    db_path: Path = DEFAULT_DB_PATH,
) -> List[Dict[str, Any]]:
    """Load chronological sentiment snapshots for charting & 7-day velocity delta."""
    sym = (ticker or "").strip().upper()
    try:
        return get_storage(db_path=db_path).get_sentiment_history(ticker=sym, days=int(limit))
    except Exception:
        return []


# -----------------------------------------------------------------------------
# Source 1: Free X (Twitter) Connector (twifork / twikit)
# -----------------------------------------------------------------------------
async def _fetch_x_dual_lens_async(
    ticker: str,
    company_name: str,
    custom_handles: Optional[List[str]] = None,
    max_retail: int = 60,
) -> tuple[List[SocialPost], SourceStatus]:
    """
    Async Dual-Lens X scraper via twifork (`from twikit import Client`).
    Respects rate limits by batching Specialist handles into 2-3 OR queries and capping Retail at 60 posts.
    Falls back cleanly if X_AUTH_TOKEN / X_CT0 are missing, expired, or throttled.
    """
    auth_token = _get_secret("X_AUTH_TOKEN")
    ct0 = _get_secret("X_CT0")
    if not auth_token or not ct0:
        return [], SourceStatus(
            source="x_twitter",
            ok=False,
            count=0,
            warning="X (Twitter) cookies (X_AUTH_TOKEN / X_CT0) not configured. Running cleanly on Reddit, Google News, and yfinance feeds.",
        )

    try:
        from twikit import Client  # installed via twifork[impersonate]
    except Exception as exc:
        return [], SourceStatus(
            source="x_twitter",
            ok=False,
            count=0,
            warning=f"twifork/twikit import unavailable ({exc}). Continuing with always-on free sources.",
        )

    try:
        try:
            client = Client("en-US", impersonate="chrome124")
        except TypeError:
            client = Client("en-US")

        client.set_cookies({"auth_token": auth_token, "ct0": ct0})
        logged_in = await client.is_logged_in()
        if not logged_in:
            return [], SourceStatus(
                source="x_twitter",
                ok=False,
                count=0,
                warning="X session cookies appear expired or invalid (is_logged_in=False). Update X_AUTH_TOKEN & X_CT0; using fallback feeds.",
            )

        posts: List[SocialPost] = []
        seen_texts: set[str] = set()
        handles = load_specialist_handles(custom_handles)

        def _tweet_to_post(tw: Any, is_spec: bool) -> Optional[SocialPost]:
            txt = str(getattr(tw, "full_text", None) or getattr(tw, "text", None) or "").strip()
            if _is_spam_or_noise(txt):
                return None
            norm_txt = re.sub(r"\s+", " ", txt.lower())[:160]
            if norm_txt in seen_texts:
                return None
            seen_texts.add(norm_txt)
            user_obj = getattr(tw, "user", None)
            screen_name = str(getattr(user_obj, "screen_name", None) or "unknown")
            author_name = str(getattr(user_obj, "name", None) or screen_name)
            tw_id = str(getattr(tw, "id", "") or abs(hash(norm_txt)))
            likes = int(getattr(tw, "favorite_count", 0) or 0)
            reposts = int(getattr(tw, "retweet_count", 0) or 0)
            replies = int(getattr(tw, "reply_count", 0) or 0)
            eng = float(likes + 2 * reposts + 1.5 * replies)
            created_at = str(getattr(tw, "created_at", "") or datetime.datetime.now(datetime.timezone.utc).isoformat())
            return SocialPost(
                id=f"x_{tw_id}",
                source="x_specialist" if is_spec else "x_retail",
                author=author_name,
                handle_or_outlet=f"@{screen_name}",
                text=txt[:500],
                url=f"https://x.com/{screen_name}/status/{tw_id}",
                published_at=created_at,
                likes=likes,
                reposts=reposts,
                comments=replies,
                engagement_score=eng,
                is_specialist=is_spec,
            )

        # Lens A: Vetted Specialists (batch handles into up to 2 chunks of <= 14 handles to respect 50 req/15m)
        short_name = company_name.split(",")[0].split()[0] if company_name else ticker
        handle_chunks = [handles[i : i + 14] for i in range(0, min(len(handles), 28), 14)]
        for chunk in handle_chunks:
            from_clause = " OR ".join(f"from:{h}" for h in chunk)
            spec_query = f"(${ticker} OR \"{short_name}\") ({from_clause}) lang:en"
            try:
                spec_res = await client.search_tweet(spec_query, "Latest", count=20)
                for tw in list(spec_res or []):
                    p = _tweet_to_post(tw, is_spec=True)
                    if p:
                        posts.append(p)
            except Exception:
                # Non-fatal per batch
                pass

        # Lens B: Retail Stream (single Latest query, capped at max_retail)
        cap_retail = max(10, min(80, int(max_retail)))
        retail_query = f"${ticker} lang:en -filter:links"
        retail_res = await client.search_tweet(retail_query, "Latest", count=cap_retail)
        specialist_set = {h.lower() for h in handles}
        retail_count = 0
        for tw in list(retail_res or []):
            if retail_count >= cap_retail:
                break
            user_obj = getattr(tw, "user", None)
            sname = str(getattr(user_obj, "screen_name", "") or "").lower()
            is_spec = sname in specialist_set
            p = _tweet_to_post(tw, is_spec=is_spec)
            if p:
                posts.append(p)
                if not is_spec:
                    retail_count += 1

        return posts, SourceStatus(source="x_twitter", ok=True, count=len(posts))

    except Exception as exc:
        msg = str(exc)
        if "429" in msg or "rate" in msg.lower():
            warn = "X rate limit reached (HTTP 429). Continuing cleanly with Reddit, Google News, and yfinance feeds."
        elif "403" in msg or "401" in msg or "auth" in msg.lower():
            warn = "X authentication rejected (401/403). Refresh X_AUTH_TOKEN & X_CT0; continuing on always-on feeds."
        else:
            warn = f"X connector unavailable ({msg[:140]}). Continuing on always-on feeds."
        return [], SourceStatus(source="x_twitter", ok=False, count=0, warning=warn)


# -----------------------------------------------------------------------------
# Source 2: Always-On Reddit Connector
# -----------------------------------------------------------------------------
def _fetch_reddit_posts_sync(ticker: str, company_name: str) -> tuple[List[SocialPost], SourceStatus]:
    posts: List[SocialPost] = []
    seen_ids: set[str] = set()
    clean_company = (company_name or ticker).split(",")[0].split(".")[0].strip()
    query = f"{ticker} OR {clean_company}" if clean_company.upper() != ticker.upper() else ticker
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    errors: List[str] = []

    with httpx.Client(headers=headers, timeout=10.0, follow_redirects=True) as client:
        for idx, sub in enumerate(REDDIT_SUBREDDITS):
            if idx > 0:
                time.sleep(0.25)  # Polite throttling against public JSON endpoint
            url = f"https://www.reddit.com/r/{sub}/search.json?q={quote_plus(query)}&restrict_sr=1&sort=new&t=month&limit=15"
            try:
                resp = client.get(url)
                if resp.status_code == 200:
                    data = resp.json()
                    children = data.get("data", {}).get("children", [])
                    for child in children:
                        d = child.get("data", {})
                        pid = str(d.get("id") or "")
                        if not pid or pid in seen_ids:
                            continue
                        seen_ids.add(pid)
                        title = str(d.get("title") or "").strip()
                        body = str(d.get("selftext") or "").strip()
                        combined = f"{title}. {body}" if body else title
                        if _is_spam_or_noise(combined):
                            continue
                        ups = int(d.get("ups") or d.get("score") or 0)
                        num_comments = int(d.get("num_comments") or 0)
                        created_utc = d.get("created_utc")
                        pub_iso = (
                            datetime.datetime.fromtimestamp(float(created_utc), tz=datetime.timezone.utc).isoformat()
                            if created_utc
                            else datetime.datetime.now(datetime.timezone.utc).isoformat()
                        )
                        posts.append(
                            SocialPost(
                                id=f"reddit_{pid}",
                                source="reddit",
                                author=str(d.get("author") or "redditor"),
                                handle_or_outlet=f"r/{sub}",
                                text=combined[:500],
                                url=f"https://www.reddit.com{d.get('permalink', '')}",
                                published_at=pub_iso,
                                likes=ups,
                                comments=num_comments,
                                engagement_score=float(max(0, ups) + 2 * max(0, num_comments)),
                                is_specialist=(sub == "SecurityAnalysis"),
                            )
                        )
                else:
                    # Fallback to public Reddit RSS search endpoint if JSON returns 403/429
                    rss_url = f"https://www.reddit.com/r/{sub}/search.rss?q={quote_plus(query)}&restrict_sr=1&sort=new&t=month"
                    rss_resp = client.get(rss_url)
                    if rss_resp.status_code == 200:
                        feed = feedparser.parse(rss_resp.text)
                        for idx_e, entry in enumerate(getattr(feed, "entries", [])[:12]):
                            eid = str(getattr(entry, "id", "") or f"rss_{sub}_{idx_e}")
                            if eid in seen_ids:
                                continue
                            seen_ids.add(eid)
                            title = str(getattr(entry, "title", "") or "").strip()
                            if _is_spam_or_noise(title):
                                continue
                            posts.append(
                                SocialPost(
                                    id=f"reddit_{abs(hash(eid))}",
                                    source="reddit",
                                    author=str(getattr(entry, "author", "redditor") or "redditor"),
                                    handle_or_outlet=f"r/{sub}",
                                    text=title[:450],
                                    url=str(getattr(entry, "link", "") or ""),
                                    published_at=str(getattr(entry, "published", "") or datetime.datetime.now(datetime.timezone.utc).isoformat()),
                                    engagement_score=8.0,
                                    is_specialist=(sub == "SecurityAnalysis"),
                                )
                            )
                    else:
                        errors.append(f"r/{sub}: HTTP {resp.status_code}")
            except Exception as exc:
                errors.append(f"r/{sub}: {str(exc)[:60]}")

    ok = len(posts) > 0 or len(errors) < len(REDDIT_SUBREDDITS)
    warn = f"Reddit partial/throttled: {'; '.join(errors[:2])}" if (not posts and errors) else None
    return posts, SourceStatus(source="reddit", ok=ok, count=len(posts), warning=warn)


# -----------------------------------------------------------------------------
# Source 3: Google News RSS, yfinance News & Optional Finnhub/Marketaux
# -----------------------------------------------------------------------------
def _fetch_google_news_rss_sync(ticker: str, company_name: str) -> tuple[List[SocialPost], SourceStatus]:
    posts: List[SocialPost] = []
    short_co = (company_name or "").split(",")[0].strip()
    q_str = f"{ticker} {short_co} stock" if short_co and short_co.upper() != ticker else f"{ticker} stock"
    rss_url = f"https://news.google.com/rss/search?q={quote_plus(q_str)}&hl=en-US&gl=US&ceid=US:en"
    try:
        with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=10.0, follow_redirects=True) as client:
            resp = client.get(rss_url)
            resp.raise_for_status()
            feed = feedparser.parse(resp.text)
        for idx, entry in enumerate(getattr(feed, "entries", [])[:25]):
            title = str(getattr(entry, "title", "") or "").strip()
            if not title:
                continue
            source_obj = getattr(entry, "source", None)
            outlet = str(source_obj.get("title") if isinstance(source_obj, dict) else getattr(source_obj, "title", "") or "Google News")
            pub = str(getattr(entry, "published", "") or datetime.datetime.now(datetime.timezone.utc).isoformat())
            link = str(getattr(entry, "link", "") or "")
            posts.append(
                SocialPost(
                    id=f"gnews_{ticker}_{idx}",
                    source="google_news",
                    author=outlet,
                    handle_or_outlet=outlet,
                    text=title[:400],
                    url=link,
                    published_at=pub,
                    engagement_score=10.0,
                    is_specialist=True,  # News wire informs institutional/specialist context
                )
            )
        return posts, SourceStatus(source="google_news", ok=True, count=len(posts))
    except Exception as exc:
        return [], SourceStatus(source="google_news", ok=False, count=0, warning=f"Google News RSS failed: {str(exc)[:100]}")


def _fetch_yfinance_news_sync(ticker: str) -> tuple[List[SocialPost], SourceStatus, Optional[float], str]:
    posts: List[SocialPost] = []
    live_price: Optional[float] = None
    company_name = ticker
    try:
        t = yf.Ticker(ticker)
        try:
            fi = t.fast_info
            lp = getattr(fi, "last_price", None) or getattr(fi, "previous_close", None)
            if lp and float(lp) > 0:
                live_price = round(float(lp), 2)
        except Exception:
            pass
        try:
            info = t.info or {}
            company_name = str(info.get("longName") or info.get("shortName") or ticker)
            if live_price is None:
                rp = info.get("currentPrice") or info.get("regularMarketPrice")
                if rp:
                    live_price = round(float(rp), 2)
        except Exception:
            pass

        raw_news = getattr(t, "news", None) or []
        for idx, item in enumerate(raw_news[:20]):
            content = item.get("content") if isinstance(item.get("content"), dict) else item
            title = str(content.get("title") or "").strip()
            summary = str(content.get("summary") or content.get("description") or "").strip()
            if not title:
                continue
            provider = content.get("provider")
            if isinstance(provider, dict):
                outlet = str(provider.get("displayName") or "Yahoo Finance")
            else:
                outlet = str(item.get("publisher") or "Yahoo Finance")
            canon = content.get("canonicalUrl")
            link = str(canon.get("url") if isinstance(canon, dict) else item.get("link") or "")
            pub = str(content.get("pubDate") or item.get("providerPublishTime") or "")
            combined = f"{title}. {summary[:220]}" if summary else title
            posts.append(
                SocialPost(
                    id=f"yf_{ticker}_{idx}",
                    source="yfinance_news",
                    author=outlet,
                    handle_or_outlet=outlet,
                    text=combined[:450],
                    url=link,
                    published_at=pub,
                    engagement_score=12.0,
                    is_specialist=True,
                )
            )
        return posts, SourceStatus(source="yfinance_news", ok=True, count=len(posts)), live_price, company_name
    except Exception as exc:
        # Fallback to Yahoo Finance RSS headline feed if yfinance .news fails
        try:
            yf_rss = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={quote_plus(ticker)}&region=US&lang=en-US"
            with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=8.0, follow_redirects=True) as client:
                r_rss = client.get(yf_rss)
                if r_rss.status_code == 200:
                    feed = feedparser.parse(r_rss.text)
                    for idx, entry in enumerate(getattr(feed, "entries", [])[:15]):
                        title = str(getattr(entry, "title", "") or "").strip()
                        if title:
                            posts.append(
                                SocialPost(
                                    id=f"yf_rss_{ticker}_{idx}",
                                    source="yfinance_news",
                                    author="Yahoo Finance",
                                    handle_or_outlet="Yahoo Finance RSS",
                                    text=title[:450],
                                    url=str(getattr(entry, "link", "") or ""),
                                    published_at=str(getattr(entry, "published", "") or ""),
                                    engagement_score=10.0,
                                    is_specialist=True,
                                )
                            )
            if posts:
                return posts, SourceStatus(source="yfinance_news", ok=True, count=len(posts)), live_price, company_name
        except Exception:
            pass
        return [], SourceStatus(source="yfinance_news", ok=False, count=0, warning=f"yfinance news error: {str(exc)[:100]}"), live_price, company_name


def _fetch_optional_apis_sync(ticker: str) -> tuple[List[SocialPost], List[SourceStatus]]:
    """Optionally query Finnhub and Marketaux if API keys exist in .env or st.secrets."""
    posts: List[SocialPost] = []
    statuses: List[SourceStatus] = []

    finnhub_key = _get_secret("FINNHUB_API_KEY")
    if finnhub_key:
        today = datetime.date.today()
        week_ago = today - datetime.timedelta(days=7)
        try:
            url = (
                f"https://finnhub.io/api/v1/company-news"
                f"?symbol={quote_plus(ticker)}&from={week_ago.isoformat()}&to={today.isoformat()}&token={finnhub_key}"
            )
            with httpx.Client(timeout=8.0) as client:
                r = client.get(url)
                r.raise_for_status()
                items = r.json() if isinstance(r.json(), list) else []
            for idx, it in enumerate(items[:15]):
                headline = str(it.get("headline") or "").strip()
                if not headline:
                    continue
                posts.append(
                    SocialPost(
                        id=f"finnhub_{ticker}_{idx}",
                        source="finnhub",
                        author=str(it.get("source") or "Finnhub"),
                        handle_or_outlet=str(it.get("source") or "Finnhub"),
                        text=f"{headline}. {str(it.get('summary') or '')[:180]}".strip()[:420],
                        url=str(it.get("url") or ""),
                        published_at=datetime.datetime.fromtimestamp(
                            int(it.get("datetime") or time.time()), tz=datetime.timezone.utc
                        ).isoformat(),
                        engagement_score=14.0,
                        is_specialist=True,
                    )
                )
            statuses.append(SourceStatus(source="finnhub", ok=True, count=len(posts)))
        except Exception as exc:
            statuses.append(SourceStatus(source="finnhub", ok=False, count=0, warning=f"Finnhub error: {str(exc)[:80]}"))

    marketaux_key = _get_secret("MARKETAUX_API_KEY")
    if marketaux_key:
        m_count = 0
        try:
            url = f"https://api.marketaux.com/v1/news/all?symbols={quote_plus(ticker)}&language=en&limit=10&api_token={marketaux_key}"
            with httpx.Client(timeout=8.0) as client:
                r = client.get(url)
                r.raise_for_status()
                items = r.json().get("data", [])
            for idx, it in enumerate(items):
                title = str(it.get("title") or "").strip()
                if not title:
                    continue
                src = str(it.get("source") or "Marketaux")
                posts.append(
                    SocialPost(
                        id=f"marketaux_{ticker}_{idx}",
                        source="marketaux",
                        author=src,
                        handle_or_outlet=src,
                        text=f"{title}. {str(it.get('description') or '')[:180]}".strip()[:420],
                        url=str(it.get("url") or ""),
                        published_at=str(it.get("published_at") or ""),
                        engagement_score=14.0,
                        is_specialist=True,
                    )
                )
                m_count += 1
            statuses.append(SourceStatus(source="marketaux", ok=True, count=m_count))
        except Exception as exc:
            statuses.append(SourceStatus(source="marketaux", ok=False, count=0, warning=f"Marketaux error: {str(exc)[:80]}"))

    return posts, statuses


# -----------------------------------------------------------------------------
# Unified Parallel Orchestration
# -----------------------------------------------------------------------------
async def ingest_ticker_sentiment_async(
    ticker: str,
    custom_handles: Optional[List[str]] = None,
    force_refresh: bool = False,
    db_path: Path = DEFAULT_DB_PATH,
    max_retail_tweets: int = 60,
    skip_x: bool = False,
) -> IngestionBundle:
    """
    Concurrently ingest X (Dual-Lens), Reddit, Google News RSS, yfinance News,
    and optional Finnhub/Marketaux with 6-hour SQLite caching.
    """
    sym = (ticker or "NVDA").strip().upper()
    handle_tag = ",".join(sorted(h.strip().lstrip("@").lower() for h in (custom_handles or []) if h.strip()))
    cache_key = f"{sym}::{handle_tag or 'default'}"

    if not force_refresh:
        cached = get_cached_bundle(cache_key, db_path=db_path)
        if cached is not None:
            return cached

    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=4) as pool:
        # First get yfinance ticker name/news + baseline price cleanly alongside X/Reddit/Google
        yf_fut = loop.run_in_executor(pool, _fetch_yfinance_news_sync, sym)
        yf_posts, yf_status, live_price, company_name = await yf_fut

        if skip_x:
            async def _skipped_x():
                return [], SourceStatus(
                    source="x_twitter",
                    ok=False,
                    count=0,
                    warning="X (Twitter) skipped for remaining batch tickers after mid-batch rate-limit circuit breaker.",
                )
            x_coro = _skipped_x()
        else:
            x_coro = _fetch_x_dual_lens_async(
                sym, company_name, custom_handles=custom_handles, max_retail=max_retail_tweets
            )
        reddit_fut = loop.run_in_executor(pool, _fetch_reddit_posts_sync, sym, company_name)
        gnews_fut = loop.run_in_executor(pool, _fetch_google_news_rss_sync, sym, company_name)
        opt_fut = loop.run_in_executor(pool, _fetch_optional_apis_sync, sym)

        (x_posts, x_status), (reddit_posts, reddit_status), (gnews_posts, gnews_status), (opt_posts, opt_statuses) = (
            await asyncio.gather(x_coro, reddit_fut, gnews_fut, opt_fut)
        )

    all_posts = x_posts + reddit_posts + yf_posts + gnews_posts + opt_posts
    statuses = [x_status, reddit_status, yf_status, gnews_status] + opt_statuses
    warnings = [s.warning for s in statuses if s.warning]

    bundle = IngestionBundle(
        ticker=sym,
        company_name=company_name,
        fetched_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        cache_hit=False,
        current_price=live_price,
        posts=all_posts,
        source_statuses=statuses,
        warnings=warnings,
    )
    save_cached_bundle(cache_key, bundle, db_path=db_path)
    return bundle


def ingest_ticker_sentiment(
    ticker: str,
    custom_handles: Optional[List[str]] = None,
    force_refresh: bool = False,
    db_path: Path = DEFAULT_DB_PATH,
    max_retail_tweets: int = 60,
    skip_x: bool = False,
) -> IngestionBundle:
    """Synchronous entrypoint safe to invoke from Streamlit threads or CLI tests."""
    try:
        asyncio.get_running_loop()
        # Inside an active event loop -> run cleanly inside dedicated worker thread
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(
                lambda: asyncio.run(
                    ingest_ticker_sentiment_async(
                        ticker=ticker,
                        custom_handles=custom_handles,
                        force_refresh=force_refresh,
                        db_path=db_path,
                        max_retail_tweets=max_retail_tweets,
                        skip_x=skip_x,
                    )
                )
            ).result()
    except RuntimeError:
        return asyncio.run(
            ingest_ticker_sentiment_async(
                ticker=ticker,
                custom_handles=custom_handles,
                force_refresh=force_refresh,
                db_path=db_path,
                max_retail_tweets=max_retail_tweets,
                skip_x=skip_x,
            )
        )
