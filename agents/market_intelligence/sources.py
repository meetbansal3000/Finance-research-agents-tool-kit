"""
agents/market_intelligence/sources.py - Thread-safe, per-run memoized source adapter hub
wrapping existing repository data connectors for the 23-agent Market Intelligence hierarchy.

Invariants:
- Reuses existing modules (`tools.data_layer`, `data.quant_compute`, `data.sentiment_ingest`,
  `tools.google_news_scraper`, `tools.market_data_feed`, `tools.deep_researcher_client`,
  `tools.agent_reach_client`, `tools.sec_cik`, `tools.ledger`) with zero duplicate fetchers.
- Supports dependency injection via `overrides` and deterministic `offline=True` mode.
- Records genuine fetched facts in `self.ledger` when provided and never fabricates numbers.
"""

from __future__ import annotations

import datetime
import math
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from tools.ledger import ProvenanceLedger
from tools.turn_scope import current_turn_scope


def _is_cacheable_source_result(value: Any) -> bool:
    """Return False for transient failures so TurnScope/hub retries can refetch."""
    if value is None:
        return False
    if isinstance(value, dict):
        if value.get("reason") == "offline_mode":
            return True
        status = str(value.get("status") or "").lower()
        if status in ("data_unavailable", "unavailable", "error"):
            return False
        if value.get("available") is False and status not in ("ok", "partial"):
            return False
        if (
            value
            and "status" not in value
            and all(isinstance(v, dict) and "status" in v for v in value.values())
        ):
            if all(
                str(v.get("status") or "").lower() in ("data_unavailable", "unavailable", "error")
                for v in value.values()
            ):
                return all(v.get("reason") == "offline_mode" for v in value.values())
    return True


def _clean_ticker(ticker: str) -> str:
    return str(ticker or "").strip().upper()


def _safe_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
        if not math.isfinite(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _df_to_records(df: Any, max_rows: int = 25) -> List[Dict[str, Any]]:
    """Safely convert a pandas DataFrame into JSON-friendly record dicts."""
    if df is None:
        return []
    try:
        if getattr(df, "empty", True):
            return []
        trimmed = df.head(max_rows)
        if getattr(trimmed, "index", None) is not None and getattr(trimmed.index, "name", None):
            trimmed = trimmed.reset_index()
        elif hasattr(trimmed, "index") and not isinstance(trimmed.index, range):
            # Include meaningful DatetimeIndex/string index (e.g. earnings_dates)
            trimmed = trimmed.reset_index()
        raw_records = trimmed.to_dict(orient="records")
    except Exception:
        return []

    records: List[Dict[str, Any]] = []
    for row in raw_records:
        clean_row: Dict[str, Any] = {}
        for k, v in row.items():
            key = str(k)
            if v is None:
                clean_row[key] = None
            elif isinstance(v, (bool, int, str)):
                clean_row[key] = v
            elif isinstance(v, float):
                clean_row[key] = v if math.isfinite(v) else None
            elif hasattr(v, "isoformat"):
                try:
                    clean_row[key] = v.isoformat()
                except Exception:
                    clean_row[key] = str(v)
            else:
                num = _safe_float(v)
                clean_row[key] = num if num is not None else str(v)
        records.append(clean_row)
    return records


def _unavailable_payload(source: str, reason: str, **extra: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "status": "data_unavailable",
        "available": False,
        "source": source,
        "reason": reason,
    }
    payload.update(extra)
    return payload


class MarketIntelligenceSourceHub:
    """
    Thread-safe, per-run memoized adapter over existing repository data connectors.

    Each unique `(method_name, normalized_args)` key is computed at most once per hub instance.
    Independent keys execute concurrently without blocking one another.
    """

    def __init__(
        self,
        ledger: Optional[ProvenanceLedger] = None,
        overrides: Optional[Dict[str, Any]] = None,
        offline: bool = False,
        data_layer: Optional[Any] = None,
        max_concurrent_data_calls: int = 8,
    ) -> None:
        if max_concurrent_data_calls < 1:
            raise ValueError("max_concurrent_data_calls must be >= 1")
        self.ledger = ledger
        self.overrides: Dict[str, Any] = dict(overrides or {})
        self.offline = bool(offline)
        self.max_concurrent_data_calls = int(max_concurrent_data_calls)
        self._explicit_data_layer = data_layer
        self._data_layer_instance: Optional[Any] = None
        self._polymarket_provider: Optional[Any] = None

        self._lock = threading.RLock()
        self._cache: Dict[str, Any] = {}
        self._key_locks: Dict[str, threading.Lock] = {}
        self.fetch_counts: Dict[str, int] = {}

    def get_fetch_stats(self) -> Dict[str, int]:
        """Return a thread-safe snapshot of upstream fetch counts keyed by cache key."""
        with self._lock:
            return dict(self.fetch_counts)

    def _get_data_layer(self) -> Any:
        if self._explicit_data_layer is not None:
            return self._explicit_data_layer
        with self._lock:
            if self._data_layer_instance is None:
                from tools.data_layer import DataLayer

                self._data_layer_instance = DataLayer()
            return self._data_layer_instance

    def _get_key_lock(self, key: str) -> threading.Lock:
        with self._lock:
            kl = self._key_locks.get(key)
            if kl is None:
                kl = threading.Lock()
                self._key_locks[key] = kl
            return kl

    def _memoize(self, key: str, loader: Callable[[], Any]) -> Any:
        with self._lock:
            if key in self._cache:
                return self._cache[key]

        scope = current_turn_scope()
        if scope is not None:
            def _run_in_scope() -> Any:
                value = loader()
                with self._lock:
                    self.fetch_counts[key] = self.fetch_counts.get(key, 0) + 1
                    if _is_cacheable_source_result(value):
                        self._cache[key] = value
                    else:
                        self._cache.pop(key, None)
                return value

            return scope.once_per_turn(
                f"mi_source:{id(self)}:{key}",
                _run_in_scope,
                keep_if=_is_cacheable_source_result,
            )

        kl = self._get_key_lock(key)
        with kl:
            with self._lock:
                if key in self._cache:
                    return self._cache[key]
            value = loader()
            with self._lock:
                self.fetch_counts[key] = self.fetch_counts.get(key, 0) + 1
                if _is_cacheable_source_result(value):
                    self._cache[key] = value
                else:
                    self._cache.pop(key, None)
            return value

    def _resolve_override(self, name: str, *args: Any, **kwargs: Any) -> Tuple[bool, Any]:
        if name not in self.overrides:
            return False, None
        target = self.overrides[name]
        if callable(target):
            return True, target(*args, **kwargs)
        return True, target

    def _record_ledger(
        self,
        *,
        tool: str,
        inputs: Dict[str, Any],
        output: Any,
        source: str,
        ticker: Optional[str] = None,
        source_tag: Optional[str] = None,
        period_end: Optional[str] = None,
        raw_value: Any = None,
        notes: Optional[str] = None,
        payload: Optional[Any] = None,
        input_refs: Optional[List[str]] = None,
    ) -> Optional[str]:
        if self.ledger is None:
            return None
        try:
            return self.ledger.record(
                tool=tool,
                inputs=inputs,
                output=output,
                raw_value=raw_value if raw_value is not None else output,
                source=source,
                ticker=ticker,
                source_tag=source_tag,
                period_end=period_end,
                notes=notes,
                payload=payload,
                input_refs=input_refs,
            )
        except Exception:
            return None

    # ------------------------------------------------------------------
    # 1. Fundamental Snapshot
    # ------------------------------------------------------------------
    def get_fundamental_snapshot(self, ticker: str) -> Dict[str, Any]:
        sym = _clean_ticker(ticker)
        cache_key = f"fundamental_snapshot::{sym}"

        def _load() -> Dict[str, Any]:
            has_ov, ov_val = self._resolve_override("get_fundamental_snapshot", sym)
            if has_ov:
                return ov_val.model_dump() if hasattr(ov_val, "model_dump") else ov_val
            if self.offline:
                return _unavailable_payload("data.quant_compute", "offline_mode", ticker=sym)
            try:
                from data.quant_compute import compute_fundamental_snapshot

                snap = compute_fundamental_snapshot(sym)
                data = snap.model_dump() if hasattr(snap, "model_dump") else dict(snap)
                data["status"] = "ok" if data.get("current_price") is not None else "partial"
                data["available"] = data.get("current_price") is not None
                l_id = self._record_ledger(
                    tool="market_intelligence.sources.get_fundamental_snapshot",
                    inputs={"ticker": sym},
                    output={
                        "current_price": data.get("current_price"),
                        "market_cap": data.get("market_cap"),
                        "trailing_pe": data.get("trailing_pe"),
                        "forward_pe": data.get("forward_pe"),
                        "yoy_revenue_growth_pct": data.get("yoy_revenue_growth_pct"),
                        "operating_margin_pct": data.get("operating_margin_pct"),
                    },
                    source="Yahoo Finance (data.quant_compute.compute_fundamental_snapshot)",
                    ticker=sym,
                    source_tag="yfinance",
                    notes=f"Deterministic fundamental snapshot for {sym}",
                )
                if l_id:
                    data["ledger_id"] = l_id
                return data
            except Exception as exc:
                return _unavailable_payload("data.quant_compute", str(exc)[:200], ticker=sym)

        return self._memoize(cache_key, _load)

    # ------------------------------------------------------------------
    # 2. Quotes (single & batch)
    # ------------------------------------------------------------------
    def get_quote(self, ticker: str) -> Dict[str, Any]:
        sym = _clean_ticker(ticker)
        cache_key = f"quote::{sym}"

        def _load() -> Dict[str, Any]:
            has_ov, ov_val = self._resolve_override("get_quote", sym)
            if has_ov:
                return ov_val
            if self.offline:
                return _unavailable_payload("tools.data_layer.get_quote", "offline_mode", ticker=sym, price=None)
            try:
                dl = self._get_data_layer()
                res = dl.get_quote(sym, ledger=self.ledger)
                if isinstance(res, dict) and res.get("price") is not None:
                    return {**res, "status": "ok", "available": True}
                return _unavailable_payload("tools.data_layer.get_quote", "empty_quote", ticker=sym, price=None)
            except Exception as exc:
                return _unavailable_payload("tools.data_layer.get_quote", str(exc)[:200], ticker=sym, price=None)

        return self._memoize(cache_key, _load)

    def get_quotes_batch(self, tickers: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        clean_list = tuple(dict.fromkeys(_clean_ticker(t) for t in tickers if _clean_ticker(t)))
        cache_key = f"quotes_batch::{','.join(clean_list)}"

        def _load() -> Dict[str, Dict[str, Any]]:
            has_ov, ov_val = self._resolve_override("get_quotes_batch", list(clean_list))
            if has_ov:
                return ov_val
            if not clean_list:
                return {}
            if self.offline:
                return {
                    sym: _unavailable_payload("tools.data_layer.get_quotes_batch", "offline_mode", ticker=sym, price=None)
                    for sym in clean_list
                }
            try:
                dl = self._get_data_layer()
                raw = dl.get_quotes_batch(list(clean_list), ledger=self.ledger)
                out: Dict[str, Dict[str, Any]] = {}
                for sym, item in raw.items():
                    if isinstance(item, dict) and item.get("price") is not None and "error" not in item:
                        out[sym] = {**item, "status": "ok", "available": True}
                    else:
                        reason = str((item or {}).get("error") or "quote_missing")
                        out[sym] = _unavailable_payload("tools.data_layer.get_quotes_batch", reason[:200], ticker=sym, price=None)
                return out
            except Exception as exc:
                return {
                    sym: _unavailable_payload("tools.data_layer.get_quotes_batch", str(exc)[:200], ticker=sym, price=None)
                    for sym in clean_list
                }

        return self._memoize(cache_key, _load)

    # ------------------------------------------------------------------
    # 3. OHLCV History
    # ------------------------------------------------------------------
    def get_ohlcv_history(
        self,
        ticker: str,
        period: str = "3mo",
        interval: str = "1d",
    ) -> Dict[str, Any]:
        sym = _clean_ticker(ticker)
        per = str(period or "3mo").strip().lower()
        iv = str(interval or "1d").strip().lower()
        cache_key = f"ohlcv::{sym}::{per}::{iv}"

        def _load() -> Dict[str, Any]:
            has_ov, ov_val = self._resolve_override("get_ohlcv_history", sym, per, iv)
            if has_ov:
                return ov_val
            if self.offline:
                return _unavailable_payload(
                    "tools.market_data_feed",
                    "offline_mode",
                    ticker=sym,
                    period=per,
                    interval=iv,
                    bars=None,
                    row_count=0,
                )
            try:
                from tools.market_data_feed import UnsupportedAssetError, fetch_yfinance_bars

                try:
                    bars = fetch_yfinance_bars(sym, interval=iv, lookback=per)
                    source_name = "tools.market_data_feed.fetch_yfinance_bars"
                except UnsupportedAssetError:
                    import yfinance as yf

                    bars = yf.Ticker(sym).history(period=per, interval=iv, auto_adjust=True)
                    source_name = "yfinance.Ticker.history"

                if bars is None or getattr(bars, "empty", True):
                    return _unavailable_payload(
                        source_name,
                        "empty_history",
                        ticker=sym,
                        period=per,
                        interval=iv,
                        bars=bars,
                        row_count=0,
                    )

                last_idx = bars.index[-1]
                last_date = last_idx.isoformat() if hasattr(last_idx, "isoformat") else str(last_idx)
                last_close = _safe_float(bars["Close"].dropna().iloc[-1]) if "Close" in bars.columns else None
                l_id = self._record_ledger(
                    tool="market_intelligence.sources.get_ohlcv_history",
                    inputs={"ticker": sym, "period": per, "interval": iv},
                    output={"row_count": int(len(bars)), "last_close": last_close, "last_bar": last_date},
                    source=source_name,
                    ticker=sym,
                    source_tag="yfinance",
                    period_end=last_date[:10] if len(last_date) >= 10 else None,
                    notes=f"OHLCV bars for {sym} ({per}, {iv})",
                )
                result: Dict[str, Any] = {
                    "status": "ok",
                    "available": True,
                    "ticker": sym,
                    "period": per,
                    "interval": iv,
                    "source": source_name,
                    "bars": bars,
                    "row_count": int(len(bars)),
                    "last_close": last_close,
                    "last_bar": last_date,
                }
                if l_id:
                    result["ledger_id"] = l_id
                return result
            except Exception as exc:
                return _unavailable_payload(
                    "tools.market_data_feed",
                    str(exc)[:200],
                    ticker=sym,
                    period=per,
                    interval=iv,
                    bars=None,
                    row_count=0,
                )

        return self._memoize(cache_key, _load)

    # ------------------------------------------------------------------
    # 4. Sentiment Bundle
    # ------------------------------------------------------------------
    def get_sentiment_bundle(self, ticker: str) -> Dict[str, Any]:
        sym = _clean_ticker(ticker)
        cache_key = f"sentiment_bundle::{sym}"

        def _load() -> Dict[str, Any]:
            has_ov, ov_val = self._resolve_override("get_sentiment_bundle", sym)
            if has_ov:
                return ov_val.model_dump() if hasattr(ov_val, "model_dump") else ov_val
            if self.offline:
                return _unavailable_payload(
                    "data.sentiment_ingest",
                    "offline_mode",
                    ticker=sym,
                    posts=[],
                    source_statuses=[],
                    warnings=["Offline mode enabled; sentiment ingestion skipped."],
                )
            try:
                from data.sentiment_ingest import ingest_ticker_sentiment

                bundle = ingest_ticker_sentiment(sym)
                data = bundle.model_dump() if hasattr(bundle, "model_dump") else dict(bundle)
                post_count = len(data.get("posts") or [])
                data["status"] = "ok" if post_count > 0 else "partial"
                data["available"] = post_count > 0
                l_id = self._record_ledger(
                    tool="market_intelligence.sources.get_sentiment_bundle",
                    inputs={"ticker": sym},
                    output={"post_count": post_count, "cache_hit": bool(data.get("cache_hit", False))},
                    source="data.sentiment_ingest.ingest_ticker_sentiment",
                    ticker=sym,
                    source_tag="SENTIMENT_INGEST",
                    notes=f"Multi-source sentiment bundle for {sym} ({post_count} posts)",
                )
                if l_id:
                    data["ledger_id"] = l_id
                return data
            except Exception as exc:
                return _unavailable_payload(
                    "data.sentiment_ingest",
                    str(exc)[:200],
                    ticker=sym,
                    posts=[],
                    source_statuses=[],
                    warnings=[str(exc)[:200]],
                )

        return self._memoize(cache_key, _load)

    # ------------------------------------------------------------------
    # 5. Ticker News & World News
    # ------------------------------------------------------------------
    def get_news_articles(self, ticker: str) -> Dict[str, Any]:
        sym = _clean_ticker(ticker)
        cache_key = f"news_articles::{sym}"

        def _load() -> Dict[str, Any]:
            has_ov, ov_val = self._resolve_override("get_news_articles", sym)
            if has_ov:
                return ov_val
            if self.offline:
                return _unavailable_payload(
                    "tools.google_news_scraper",
                    "offline_mode",
                    ticker=sym,
                    news_count=0,
                    news_sentiment=None,
                    news_bias="UNKNOWN",
                    catalysts=[],
                    headlines=[],
                    sources=[],
                )
            try:
                from tools.google_news_scraper import fetch_ticker_due_diligence_news

                res = fetch_ticker_due_diligence_news(sym)
                count = int(res.get("news_count", 0) or 0)
                status = "ok" if count > 0 else "data_unavailable"
                out = {**res, "status": status, "available": count > 0, "source": "tools.google_news_scraper"}
                if count > 0:
                    l_id = self._record_ledger(
                        tool="market_intelligence.sources.get_news_articles",
                        inputs={"ticker": sym},
                        output={
                            "news_count": count,
                            "news_sentiment": res.get("news_sentiment"),
                            "catalysts": res.get("catalysts"),
                        },
                        source="Google News Scraper (tools.google_news_scraper)",
                        ticker=sym,
                        source_tag="GOOGLE_NEWS",
                        notes=f"Due diligence news for {sym} ({count} articles)",
                    )
                    if l_id:
                        out["ledger_id"] = l_id
                return out
            except Exception as exc:
                return _unavailable_payload(
                    "tools.google_news_scraper",
                    str(exc)[:200],
                    ticker=sym,
                    news_count=0,
                    news_sentiment=None,
                    news_bias="UNKNOWN",
                    catalysts=[],
                    headlines=[],
                    sources=[],
                )

        return self._memoize(cache_key, _load)

    def get_world_news(self) -> Dict[str, Any]:
        cache_key = "world_news"

        def _load() -> Dict[str, Any]:
            has_ov, ov_val = self._resolve_override("get_world_news")
            if has_ov:
                return ov_val
            if self.offline:
                return _unavailable_payload(
                    "tools.google_news_scraper",
                    "offline_mode",
                    article_count=0,
                    articles=[],
                    ticker_signals={},
                )
            try:
                from tools.google_news_scraper import get_cached_market_news_intel

                res = get_cached_market_news_intel(topics=("BUSINESS", "TECHNOLOGY", "WORLD"))
                count = int(res.get("article_count", len(res.get("articles") or [])) or 0)
                out = {
                    **res,
                    "status": "ok" if count > 0 else "data_unavailable",
                    "available": count > 0,
                    "source": "tools.google_news_scraper.get_cached_market_news_intel",
                }
                if count > 0:
                    l_id = self._record_ledger(
                        tool="market_intelligence.sources.get_world_news",
                        inputs={"topics": ["BUSINESS", "TECHNOLOGY", "WORLD"]},
                        output={"article_count": count, "topics": res.get("topics", [])},
                        source="Google News Topic Intel",
                        source_tag="GOOGLE_NEWS",
                        notes=f"Cached market/world news intel ({count} articles)",
                    )
                    if l_id:
                        out["ledger_id"] = l_id
                return out
            except Exception as exc:
                return _unavailable_payload(
                    "tools.google_news_scraper",
                    str(exc)[:200],
                    article_count=0,
                    articles=[],
                    ticker_signals={},
                )

        return self._memoize(cache_key, _load)

    # ------------------------------------------------------------------
    # 6. Deep Researcher Client
    # ------------------------------------------------------------------
    def get_deep_research(self, query: str, ticker: str) -> Dict[str, Any]:
        sym = _clean_ticker(ticker)
        clean_query = str(query or "").strip()
        cache_key = f"deep_research::{sym}::{clean_query}"

        def _load() -> Dict[str, Any]:
            has_ov, ov_val = self._resolve_override("get_deep_research", clean_query, sym)
            if has_ov:
                return ov_val
            if self.offline:
                return _unavailable_payload("tools.deep_researcher_client", "offline_mode", ticker=sym, query=clean_query, content="")
            if not clean_query:
                return _unavailable_payload("tools.deep_researcher_client", "empty_query", ticker=sym, query=clean_query, content="")
            try:
                from tools.deep_researcher_client import DeepResearcherClient

                client = DeepResearcherClient()
                health = client.check_health()
                if not health.get("reachable"):
                    return _unavailable_payload(
                        "tools.deep_researcher_client",
                        str(health.get("status") or "unreachable"),
                        ticker=sym,
                        query=clean_query,
                        content="",
                    )
                res = client.run_chat(clean_query, ledger=self.ledger, ticker=sym)
                if res.get("ok") and res.get("content"):
                    return {
                        **res,
                        "status": "ok",
                        "available": True,
                        "ticker": sym,
                        "query": clean_query,
                        "source": "tools.deep_researcher_client.DeepResearcherClient",
                    }
                return _unavailable_payload(
                    "tools.deep_researcher_client",
                    str(res.get("error") or "empty_response"),
                    ticker=sym,
                    query=clean_query,
                    content="",
                )
            except Exception as exc:
                return _unavailable_payload(
                    "tools.deep_researcher_client",
                    str(exc)[:200],
                    ticker=sym,
                    query=clean_query,
                    content="",
                )

        return self._memoize(cache_key, _load)

    # ------------------------------------------------------------------
    # 7. Agent Reach Intel
    # ------------------------------------------------------------------
    def get_agent_reach_intel(self, ticker: str) -> Dict[str, Any]:
        sym = _clean_ticker(ticker)
        cache_key = f"agent_reach::{sym}"

        def _load() -> Dict[str, Any]:
            has_ov, ov_val = self._resolve_override("get_agent_reach_intel", sym)
            if has_ov:
                return ov_val
            if self.offline:
                return _unavailable_payload(
                    "tools.agent_reach_client",
                    "offline_mode",
                    ticker=sym,
                    reach_count=0,
                    reach_sentiment=None,
                    reach_catalysts=[],
                    reach_titles=[],
                    reach_sources=[],
                )
            try:
                from tools.agent_reach_client import AgentReachClient

                client = AgentReachClient()
                if not client.is_available():
                    return _unavailable_payload(
                        "tools.agent_reach_client",
                        "cli_not_installed",
                        ticker=sym,
                        reach_count=0,
                        reach_sentiment=None,
                        reach_catalysts=[],
                        reach_titles=[],
                        reach_sources=[],
                    )
                res = client.fetch_ticker_due_diligence(sym, ledger=self.ledger)
                count = int(res.get("reach_count", 0) or 0)
                return {
                    **res,
                    "status": "ok" if count > 0 else "data_unavailable",
                    "available": count > 0,
                    "source": "tools.agent_reach_client.AgentReachClient",
                }
            except Exception as exc:
                return _unavailable_payload(
                    "tools.agent_reach_client",
                    str(exc)[:200],
                    ticker=sym,
                    reach_count=0,
                    reach_sentiment=None,
                    reach_catalysts=[],
                    reach_titles=[],
                    reach_sources=[],
                )

        return self._memoize(cache_key, _load)

    # ------------------------------------------------------------------
    # 8. Ownership, Insider, Short Interest & Earnings Data
    # ------------------------------------------------------------------
    def get_ownership_and_short_data(self, ticker: str) -> Dict[str, Any]:
        sym = _clean_ticker(ticker)
        cache_key = f"ownership_short::{sym}"

        def _load() -> Dict[str, Any]:
            has_ov, ov_val = self._resolve_override("get_ownership_and_short_data", sym)
            if has_ov:
                return ov_val
            cik = self.get_sec_cik(sym)
            if self.offline:
                return _unavailable_payload(
                    "yfinance+sec_cik",
                    "offline_mode",
                    ticker=sym,
                    cik=cik,
                    insider_transactions=[],
                    institutional_holders=[],
                    mutualfund_holders=[],
                    major_holders=[],
                    earnings_dates=[],
                    short_interest={
                        "shares_short": None,
                        "shares_short_prior_month": None,
                        "short_percent_of_float": None,
                        "short_ratio": None,
                        "float_shares": None,
                        "shares_outstanding": None,
                    },
                    warnings=["Offline mode enabled; ownership and short-interest fetch skipped."],
                )

            warnings: List[str] = []
            try:
                import yfinance as yf

                t = yf.Ticker(sym)
            except Exception as exc:
                return _unavailable_payload(
                    "yfinance+sec_cik",
                    str(exc)[:200],
                    ticker=sym,
                    cik=cik,
                    insider_transactions=[],
                    institutional_holders=[],
                    mutualfund_holders=[],
                    major_holders=[],
                    earnings_dates=[],
                    short_interest={},
                    warnings=[str(exc)[:200]],
                )

            def _safe_attr_records(attr_name: str, max_rows: int = 25) -> List[Dict[str, Any]]:
                try:
                    df = getattr(t, attr_name, None)
                    return _df_to_records(df, max_rows=max_rows)
                except Exception as exc:
                    warnings.append(f"{attr_name} unavailable: {str(exc)[:120]}")
                    return []

            info: Dict[str, Any] = {}
            try:
                raw_info = t.info
                if isinstance(raw_info, dict):
                    info = raw_info
            except Exception as exc:
                warnings.append(f"info unavailable: {str(exc)[:120]}")

            insider_tx = _safe_attr_records("insider_transactions", max_rows=30)
            inst_holders = _safe_attr_records("institutional_holders", max_rows=20)
            mf_holders = _safe_attr_records("mutualfund_holders", max_rows=20)
            major_holders = _safe_attr_records("major_holders", max_rows=15)
            earnings_dates = _safe_attr_records("earnings_dates", max_rows=16)

            short_interest = {
                "shares_short": _safe_float(info.get("sharesShort")),
                "shares_short_prior_month": _safe_float(info.get("sharesShortPriorMonth")),
                "short_percent_of_float": _safe_float(info.get("shortPercentOfFloat")),
                "short_ratio": _safe_float(info.get("shortRatio")),
                "date_short_interest": info.get("dateShortInterest"),
                "float_shares": _safe_float(info.get("floatShares")),
                "shares_outstanding": _safe_float(info.get("sharesOutstanding")),
                "held_percent_insiders": _safe_float(info.get("heldPercentInsiders")),
                "held_percent_institutions": _safe_float(info.get("heldPercentInstitutions")),
            }

            has_short_vals = any(short_interest.get(k) is not None for k in ("shares_short", "short_percent_of_float", "short_ratio"))
            has_any = bool(insider_tx or inst_holders or mf_holders or major_holders or earnings_dates or has_short_vals)
            status = "ok" if (has_short_vals and (insider_tx or inst_holders)) else ("partial" if has_any else "data_unavailable")

            payload: Dict[str, Any] = {
                "status": status,
                "available": has_any,
                "source": "yfinance+tools.sec_cik",
                "ticker": sym,
                "cik": cik,
                "as_of": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "insider_transactions": insider_tx,
                "institutional_holders": inst_holders,
                "mutualfund_holders": mf_holders,
                "major_holders": major_holders,
                "earnings_dates": earnings_dates,
                "short_interest": short_interest,
                "warnings": warnings,
            }

            if has_any:
                l_id = self._record_ledger(
                    tool="market_intelligence.sources.get_ownership_and_short_data",
                    inputs={"ticker": sym, "cik": cik},
                    output={
                        "insider_tx_count": len(insider_tx),
                        "institutional_holders_count": len(inst_holders),
                        "earnings_dates_count": len(earnings_dates),
                        "short_percent_of_float": short_interest.get("short_percent_of_float"),
                        "short_ratio": short_interest.get("short_ratio"),
                    },
                    source="Yahoo Finance Ownership/Short Data + SEC CIK",
                    ticker=sym,
                    source_tag="yfinance",
                    notes=f"Ownership, insider, short-interest, and earnings dates for {sym}",
                )
                if l_id:
                    payload["ledger_id"] = l_id
            return payload

        return self._memoize(cache_key, _load)

    # ------------------------------------------------------------------
    # 9. Macro Series & SEC CIK
    # ------------------------------------------------------------------
    def get_macro_series(self, series_id: str) -> Dict[str, Any]:
        sid = str(series_id or "").strip().upper()
        cache_key = f"macro::{sid}"

        def _load() -> Dict[str, Any]:
            has_ov, ov_val = self._resolve_override("get_macro_series", sid)
            if has_ov:
                return ov_val
            if self.offline:
                return _unavailable_payload("tools.data_layer.get_macro_series", "offline_mode", series_id=sid, value=None)
            try:
                dl = self._get_data_layer()
                res = dl.get_macro_series(sid, ledger=self.ledger)
                if isinstance(res, dict) and res.get("value") is not None:
                    return {**res, "status": "ok", "available": True}
                return _unavailable_payload("tools.data_layer.get_macro_series", "empty_series", series_id=sid, value=None)
            except Exception as exc:
                return _unavailable_payload("tools.data_layer.get_macro_series", str(exc)[:200], series_id=sid, value=None)

        return self._memoize(cache_key, _load)

    def get_sec_cik(self, ticker: str) -> Optional[str]:
        sym = _clean_ticker(ticker)
        cache_key = f"sec_cik::{sym}"

        def _load() -> Optional[str]:
            has_ov, ov_val = self._resolve_override("get_sec_cik", sym)
            if has_ov:
                return ov_val
            if self.offline:
                # Only use in-memory static fallback when offline so we never trigger SEC network download
                from tools.sec_cik import STATIC_FALLBACK

                entry = STATIC_FALLBACK.get(sym)
                return entry[0] if entry else None
            try:
                from tools.sec_cik import resolve_cik

                return resolve_cik(sym)
            except Exception:
                return None

        return self._memoize(cache_key, _load)

    def get_sec_filing_links(self, ticker: str) -> Dict[str, str]:
        """
        Return official SEC EDGAR URLs anchored to the resolved 10-digit CIK.
        Performs zero network fetches once CIK is resolved/cached via `get_sec_cik`.
        Returns an empty dict when no valid numeric CIK is available.
        """
        sym = _clean_ticker(ticker)
        raw_cik = self.get_sec_cik(sym)
        if not raw_cik:
            return {}
        cik_digits = "".join(ch for ch in str(raw_cik).strip() if ch.isdigit())
        if not cik_digits:
            return {}
        cik10 = cik_digits.zfill(10)
        return {
            "cik": cik10,
            "companyfacts": f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json",
            "submissions": f"https://data.sec.gov/submissions/CIK{cik10}.json",
            "edgar_browse_10k": (
                f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
                f"&CIK={cik10}&type=10-K&dateb=&owner=include&count=10"
            ),
            "edgar_browse_10q": (
                f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
                f"&CIK={cik10}&type=10-Q&dateb=&owner=include&count=10"
            ),
            "edgar_browse_form4": (
                f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
                f"&CIK={cik10}&type=4&dateb=&owner=only&count=40"
            ),
            "edgar_browse_13f": (
                f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
                f"&CIK={cik10}&type=13F&dateb=&owner=include&count=10"
            ),
            "edgar_company_page": (
                f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
                f"&CIK={cik10}&owner=include&count=40"
            ),
        }

    # ------------------------------------------------------------------
    # 10. Polymarket Prediction-Market Odds (Advisory Only)
    # ------------------------------------------------------------------
    def get_polymarket_odds(
        self,
        query: str,
        limit: int = 5,
        min_liquidity: float = 1000.0,
    ) -> Dict[str, Any]:
        """
        Fetch read-only Polymarket event probabilities for `query`.
        Advisory catalyst context only — never overrides quantitative valuation or risk gates.
        """
        clean_q = str(query or "").strip()
        cache_key = f"polymarket::{clean_q.lower()}::{int(limit)}::{int(min_liquidity)}"

        def _load() -> Dict[str, Any]:
            has_ov, ov_val = self._resolve_override("get_polymarket_odds", clean_q)
            if has_ov:
                out = dict(ov_val) if isinstance(ov_val, dict) else {"markets": list(ov_val or [])}
                out.setdefault("query", clean_q)
                out.setdefault("source_tag", "POLYMARKET_PUBLIC")
                out.setdefault("advisory_only", True)
                out.setdefault("status", "ok" if out.get("markets") is not None else "data_unavailable")
                out.setdefault("available", out.get("status") == "ok" and bool(out.get("markets")))
                if self.ledger is not None and not out.get("ledger_id"):
                    l_id = self._record_ledger(
                        tool="market_intelligence.sources.get_polymarket_odds",
                        inputs={"query": clean_q, "status": out.get("status")},
                        output=f"{len(out.get('markets') or [])} open market(s) ({out.get('status')})",
                        raw_value={
                            "query": clean_q,
                            "market_count": len(out.get("markets") or []),
                            "status": out.get("status"),
                        },
                        source=str(out.get("url") or "https://gamma-api.polymarket.com/public-search"),
                        source_tag="POLYMARKET_PUBLIC",
                        notes="Read-only advisory prediction-market odds (never overrides quant/risk gates)",
                        payload=out,
                    )
                    if l_id:
                        out["ledger_id"] = l_id
                return out

            if self.offline:
                return _unavailable_payload(
                    "terminal.providers.polymarket_provider",
                    "offline_mode",
                    query=clean_q,
                    source_tag="POLYMARKET_PUBLIC",
                    advisory_only=True,
                    markets=[],
                )
            try:
                from terminal.providers.polymarket_provider import PolymarketProvider

                with self._lock:
                    if self._polymarket_provider is None:
                        self._polymarket_provider = PolymarketProvider()
                    pm = self._polymarket_provider
                res = pm.search_markets(
                    clean_q,
                    limit=limit,
                    min_liquidity=min_liquidity,
                    offline=self.offline,
                    ledger=self.ledger,
                )
                out = dict(res)
                out["available"] = out.get("status") == "ok" and bool(out.get("markets"))
                if out.get("status") == "unavailable":
                    out["status"] = "data_unavailable"
                return out
            except Exception as exc:
                return _unavailable_payload(
                    "terminal.providers.polymarket_provider",
                    str(exc)[:200],
                    query=clean_q,
                    source_tag="POLYMARKET_PUBLIC",
                    advisory_only=True,
                    markets=[],
                )

        return self._memoize(cache_key, _load)
