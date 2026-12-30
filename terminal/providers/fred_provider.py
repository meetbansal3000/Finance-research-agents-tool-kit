"""FRED macroeconomic & US Treasury yield curve provider."""

from __future__ import annotations

import asyncio
import logging
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pandas as pd

from terminal.cache import AsyncTokenBucket, SQLiteTTLCache
from terminal.config import TerminalConfig, get_config
from terminal.providers.base import MacroSnapshot

logger = logging.getLogger(__name__)

FRED_SERIES_URL = "https://api.stlouisfed.org/fred/series/observations"
_SECRET_QS_RE = re.compile(r"([?&](?:token|api_key|apikey|key)=)[^&\s\"'<>]+", re.IGNORECASE)


def _sanitize_error(exc: Exception, secret: str = "") -> str:
    msg = str(exc)
    if secret:
        msg = msg.replace(secret, "***")
    return _SECRET_QS_RE.sub(r"\1***", msg)

YIELD_CURVE_SERIES: List[Tuple[str, str, float]] = [
    ("DGS1MO", "1M", 1 / 12),
    ("DGS3MO", "3M", 0.25),
    ("DGS6MO", "6M", 0.5),
    ("DGS1", "1Y", 1.0),
    ("DGS2", "2Y", 2.0),
    ("DGS5", "5Y", 5.0),
    ("DGS10", "10Y", 10.0),
    ("DGS20", "20Y", 20.0),
    ("DGS30", "30Y", 30.0),
]


def _clean_float(val: Any) -> Optional[float]:
    if val is None or val == ".":
        return None
    try:
        num = float(val)
        if math.isnan(num) or math.isinf(num):
            return None
        return round(num, 4)
    except (TypeError, ValueError):
        return None


class FredProvider:
    """Loads macro_daily.parquet and optionally enriches yield curve & Fed Funds via FRED API."""

    def __init__(
        self,
        config: Optional[TerminalConfig] = None,
        cache: Optional[SQLiteTTLCache] = None,
        rate_limiter: Optional[AsyncTokenBucket] = None,
        parquet_path: Optional[Path] = None,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.config = config or get_config()
        self.cache = cache or SQLiteTTLCache(self.config.cache_db)
        self.rate_limiter = rate_limiter or AsyncTokenBucket(
            self.config.fred_rpm,
            self.config.fred_burst,
        )
        self.parquet_path = parquet_path or (self.config.repo_root / "data" / "lake" / "macro_daily.parquet")
        self._external_client = client
        self._owned_client: Optional[httpx.AsyncClient] = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None or self._owned_client.is_closed:
            self._owned_client = httpx.AsyncClient(timeout=15.0)
        return self._owned_client

    async def aclose(self) -> None:
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()

    def _load_parquet_sync(self, days: int) -> Dict[str, Any]:
        if not self.parquet_path.exists():
            return {
                "as_of": "",
                "dgs3mo": None,
                "vix": None,
                "t10y2y": None,
                "history": [],
                "warnings": [f"Macro parquet not found at {self.parquet_path}"],
            }

        df = pd.read_parquet(self.parquet_path)
        if df.empty:
            return {
                "as_of": "",
                "dgs3mo": None,
                "vix": None,
                "t10y2y": None,
                "history": [],
                "warnings": [f"Macro parquet is empty at {self.parquet_path}"],
            }

        if "date" in df.columns:
            df = df.sort_values("date")

        tail_df = df.tail(max(1, days))
        history: List[Dict[str, Any]] = []
        for _, row in tail_df.iterrows():
            raw_date = row.get("date", "")
            date_str = raw_date.strftime("%Y-%m-%d") if hasattr(raw_date, "strftime") else str(raw_date)[:10]
            history.append(
                {
                    "date": date_str,
                    "dgs3mo": _clean_float(row.get("DGS3MO")),
                    "vix": _clean_float(row.get("VIXCLS")),
                    "t10y2y": _clean_float(row.get("T10Y2Y")),
                }
            )

        def _latest_non_null(col: str) -> Optional[float]:
            if col not in df.columns:
                return None
            valid = df[col].dropna()
            if valid.empty:
                return None
            return _clean_float(valid.iloc[-1])

        as_of = history[-1]["date"] if history else ""
        return {
            "as_of": as_of,
            "dgs3mo": _latest_non_null("DGS3MO"),
            "vix": _latest_non_null("VIXCLS"),
            "t10y2y": _latest_non_null("T10Y2Y"),
            "history": history,
            "warnings": [],
        }

    async def _fetch_fred_series(self, series_id: str) -> Optional[Tuple[str, float]]:
        cache_key = f"fred:series:{series_id}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            val = _clean_float(cached.get("value"))
            if val is not None:
                return str(cached.get("date", "")), val
            return None

        await self.rate_limiter.acquire()
        client = self._get_client()
        params = {
            "series_id": series_id,
            "api_key": self.config.fred_api_key,
            "file_type": "json",
            "sort_order": "desc",
            "limit": 10,
        }
        resp = await client.get(FRED_SERIES_URL, params=params)
        resp.raise_for_status()
        payload = resp.json()
        for obs in payload.get("observations", []) or []:
            val = _clean_float(obs.get("value"))
            if val is not None:
                obs_date = str(obs.get("date", ""))
                self.cache.set(
                    cache_key,
                    {"date": obs_date, "value": val},
                    ttl_seconds=self.config.fred_ttl,
                )
                return obs_date, val
        return None

    async def get_macro_snapshot(self, days: int = 90) -> MacroSnapshot:
        local = await asyncio.to_thread(self._load_parquet_sync, days)
        warnings: List[str] = list(local.get("warnings", []))
        as_of = str(local.get("as_of") or "")
        dgs3mo: Optional[float] = local.get("dgs3mo")
        vix: Optional[float] = local.get("vix")
        t10y2y: Optional[float] = local.get("t10y2y")
        fed_funds: Optional[float] = None
        yield_curve: List[Dict[str, Any]] = []

        if not self.config.has_fred_key:
            warnings.append("FRED_API_KEY not configured; using local macro_daily.parquet only")
            if dgs3mo is not None:
                yield_curve.append(
                    {
                        "series_id": "DGS3MO",
                        "tenor": "3M",
                        "maturity_years": 0.25,
                        "rate": dgs3mo,
                        "date": as_of,
                    }
                )
            return MacroSnapshot(
                as_of=as_of,
                yield_curve=yield_curve,
                t10y2y=t10y2y,
                vix=vix,
                dgs3mo=dgs3mo,
                fed_funds=fed_funds,
                history=local.get("history", []),
                warnings=warnings,
            )

        # Enrich full Treasury yield curve + FEDFUNDS via FRED API
        rates_by_series: Dict[str, float] = {}
        latest_fred_date = as_of
        for series_id, tenor, maturity_years in YIELD_CURVE_SERIES:
            try:
                fetched = await self._fetch_fred_series(series_id)
                if fetched is not None:
                    obs_date, val = fetched
                    rates_by_series[series_id] = val
                    if obs_date > latest_fred_date:
                        latest_fred_date = obs_date
                    yield_curve.append(
                        {
                            "series_id": series_id,
                            "tenor": tenor,
                            "maturity_years": maturity_years,
                            "rate": val,
                            "date": obs_date,
                        }
                    )
            except Exception as exc:
                warnings.append(f"FRED {series_id} fetch error: {_sanitize_error(exc, self.config.fred_api_key)}")

        try:
            ff = await self._fetch_fred_series("FEDFUNDS")
            if ff is not None:
                fed_funds = ff[1]
                if ff[0] > latest_fred_date:
                    latest_fred_date = ff[0]
        except Exception as exc:
            warnings.append(f"FRED FEDFUNDS fetch error: {_sanitize_error(exc, self.config.fred_api_key)}")

        if "DGS3MO" in rates_by_series:
            dgs3mo = rates_by_series["DGS3MO"]
        if "DGS10" in rates_by_series and "DGS2" in rates_by_series:
            t10y2y = round(rates_by_series["DGS10"] - rates_by_series["DGS2"], 4)

        return MacroSnapshot(
            as_of=latest_fred_date,
            yield_curve=yield_curve,
            t10y2y=t10y2y,
            vix=vix,
            dgs3mo=dgs3mo,
            fed_funds=fed_funds,
            history=local.get("history", []),
            warnings=warnings,
        )
