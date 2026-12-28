"""
scripts/build_research_lake.py
Single-source $0 Parquet Research Lake builder & integrity verifier.

Outputs (under data/lake/):
  - etf_daily.parquet        : Alpaca Basic Free REST historical SIP daily bars (2016-01-01..present)
                               for 25 liquid US ETFs (single source; never mixed with yfinance).
  - macro_daily.parquet      : FRED daily DGS3MO, VIXCLS, and T10Y2Y series.
  - ff_factors_daily.parquet : Kenneth French daily 4-factor dataset (Mkt-RF, SMB, HML, RF, Mom; decimals).

Usage:
  python scripts/build_research_lake.py
  python scripts/build_research_lake.py --verify
  python scripts/build_research_lake.py --start 2016-01-01
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import re
import sys
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import numpy as np
import pandas as pd

try:
    from dotenv import load_dotenv

    load_dotenv(override=False)
except Exception:
    pass

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LAKE_DIR = PROJECT_ROOT / "data" / "lake"
DEFAULT_START_DATE = "2016-01-01"

ETF_UNIVERSE: Tuple[str, ...] = (
    "SPY", "QQQ", "IWM", "DIA",
    "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB", "XLRE", "XLC",
    "SMH", "TLT", "IEF", "SHY", "GLD", "SLV", "USO", "HYG", "LQD", "EFA",
)

ALPACA_BARS_URL = "https://data.alpaca.markets/v2/stocks/bars"
FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
KF_FF3_URL = "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/F-F_Research_Data_Factors_daily_CSV.zip"
KF_MOM_URL = "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/F-F_Momentum_Factor_daily_CSV.zip"


def _get_with_retry(
    client: httpx.Client,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    max_retries: int = 5,
) -> httpx.Response:
    last_err: Optional[Exception] = None
    for attempt in range(max_retries):
        try:
            resp = client.get(url, headers=headers, params=params)
            if resp.status_code == 429 or resp.status_code >= 500:
                retry_after = float(resp.headers.get("Retry-After") or (1.5 * (2 ** attempt)))
                time.sleep(min(retry_after, 30.0))
                continue
            resp.raise_for_status()
            return resp
        except Exception as exc:
            last_err = exc
            if attempt + 1 >= max_retries:
                break
            time.sleep(min(1.5 * (2 ** attempt), 15.0))
    raise RuntimeError(f"GET {url} failed after {max_retries} attempts: {last_err}")


def fetch_alpaca_sip_daily_bars(
    symbols: Tuple[str, ...] = ETF_UNIVERSE,
    *,
    start_date: str = DEFAULT_START_DATE,
    end_date: Optional[str] = None,
    client: Optional[httpx.Client] = None,
) -> pd.DataFrame:
    """Fetch split+dividend adjusted SIP daily bars from Alpaca Market Data v2."""
    key_id = (os.environ.get("APCA_API_KEY_ID") or "").strip()
    secret = (os.environ.get("APCA_API_SECRET_KEY") or "").strip()
    if not (key_id and secret):
        raise RuntimeError(
            "APCA_API_KEY_ID and APCA_API_SECRET_KEY are required to pull Alpaca SIP historical daily bars."
        )

    # Free Alpaca accounts enforce a 15-minute SIP delay on the latest window.
    if end_date is None:
        end_iso = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        end_iso = f"{end_date}T23:59:59Z" if len(end_date) == 10 else end_date
    start_iso = f"{start_date}T00:00:00Z" if len(start_date) == 10 else start_date

    headers = {
        "APCA-API-KEY-ID": key_id,
        "APCA-API-SECRET-KEY": secret,
    }
    owns_client = client is None
    http = client or httpx.Client(timeout=30.0)
    rows: List[Dict[str, Any]] = []
    try:
        # Query in chunks of 5 symbols so pagination remains fast and well under page limits.
        sym_list = list(symbols)
        for i in range(0, len(sym_list), 5):
            chunk = sym_list[i : i + 5]
            page_token: Optional[str] = None
            while True:
                params: Dict[str, Any] = {
                    "symbols": ",".join(chunk),
                    "timeframe": "1Day",
                    "start": start_iso,
                    "end": end_iso,
                    "adjustment": "all",
                    "feed": "sip",
                    "limit": 10_000,
                }
                if page_token:
                    params["page_token"] = page_token
                resp = _get_with_retry(http, ALPACA_BARS_URL, headers=headers, params=params)
                payload = resp.json() or {}
                bars_by_sym = payload.get("bars") or {}
                for sym, bar_list in bars_by_sym.items():
                    for b in bar_list:
                        rows.append({
                            "date": pd.Timestamp(b["t"]).tz_convert("America/New_York").normalize().tz_localize(None),
                            "symbol": str(sym).upper(),
                            "open": float(b["o"]),
                            "high": float(b["h"]),
                            "low": float(b["l"]),
                            "close": float(b["c"]),
                            "volume": float(b["v"]),
                            "vwap": float(b.get("vw", b["c"])),
                            "trade_count": int(b.get("n", 0)),
                            "source": "alpaca_sip",
                        })
                page_token = payload.get("next_page_token")
                if not page_token:
                    break
    finally:
        if owns_client:
            http.close()

    if not rows:
        raise RuntimeError("Alpaca SIP historical query returned zero bars.")

    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values(["symbol", "date"]).reset_index(drop=True)
    return df


def fetch_fred_series(
    series_id: str,
    *,
    start_date: str = DEFAULT_START_DATE,
    client: httpx.Client,
) -> pd.Series:
    """Download a single FRED CSV series with '.' holiday markers parsed as NaN."""
    resp = _get_with_retry(client, FRED_CSV_URL, params={"id": series_id, "cosd": start_date})
    raw = pd.read_csv(io.StringIO(resp.text), na_values=[".", ""])
    date_col = "observation_date" if "observation_date" in raw.columns else raw.columns[0]
    raw[date_col] = pd.to_datetime(raw[date_col])
    raw[series_id] = pd.to_numeric(raw[series_id], errors="coerce")
    s = raw.set_index(date_col)[series_id].sort_index()
    s.index.name = "date"
    return s


def fetch_macro_daily(
    *,
    start_date: str = DEFAULT_START_DATE,
    client: Optional[httpx.Client] = None,
) -> pd.DataFrame:
    """Fetch FRED daily DGS3MO, VIXCLS, and T10Y2Y into a canonical date-indexed DataFrame."""
    owns_client = client is None
    http = client or httpx.Client(timeout=30.0)
    try:
        dgs3mo = fetch_fred_series("DGS3MO", start_date=start_date, client=http)
        vixcls = fetch_fred_series("VIXCLS", start_date=start_date, client=http)
        t10y2y = fetch_fred_series("T10Y2Y", start_date=start_date, client=http)
    finally:
        if owns_client:
            http.close()

    df = pd.concat([dgs3mo, vixcls, t10y2y], axis=1).sort_index().reset_index()
    df["date"] = pd.to_datetime(df["date"])
    df = df.dropna(subset=["DGS3MO", "VIXCLS", "T10Y2Y"], how="all")
    df["source"] = "fred_csv"
    return df.reset_index(drop=True)


def _parse_kf_zip_csv(zip_bytes: bytes, expected_cols: List[str]) -> pd.DataFrame:
    """Parse a Kenneth French daily factor zip archive into decimal fractional returns."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if not csv_names:
            raise RuntimeError("No CSV file found inside Kenneth French ZIP archive.")
        text = zf.read(csv_names[0]).decode("utf-8", errors="replace")

    data_lines: List[str] = []
    date_re = re.compile(r"^\s*(\d{8})\s*,")
    for line in text.splitlines():
        if date_re.match(line):
            data_lines.append(line.strip())
    if not data_lines:
        raise RuntimeError("Failed to locate YYYYMMDD daily rows in Kenneth French CSV.")

    parsed = pd.read_csv(io.StringIO("\n".join(data_lines)), header=None)
    if parsed.shape[1] < 1 + len(expected_cols):
        raise RuntimeError(f"Expected at least {1 + len(expected_cols)} columns, got {parsed.shape[1]}.")

    out = pd.DataFrame()
    out["date"] = pd.to_datetime(parsed.iloc[:, 0].astype(str), format="%Y%m%d")
    for idx, col_name in enumerate(expected_cols, start=1):
        # Kenneth French reports daily returns in percentage points (0.50 == 0.50%).
        out[col_name] = pd.to_numeric(parsed.iloc[:, idx], errors="coerce") / 100.0
    return out.sort_values("date").reset_index(drop=True)


def fetch_ff_factors_daily(
    *,
    start_date: str = DEFAULT_START_DATE,
    client: Optional[httpx.Client] = None,
) -> pd.DataFrame:
    """Fetch Kenneth French daily FF3 + Momentum factors merged into 4-factor DataFrame (decimals)."""
    owns_client = client is None
    http = client or httpx.Client(timeout=30.0)
    try:
        ff3_resp = _get_with_retry(http, KF_FF3_URL)
        mom_resp = _get_with_retry(http, KF_MOM_URL)
    finally:
        if owns_client:
            http.close()

    ff3 = _parse_kf_zip_csv(ff3_resp.content, ["Mkt-RF", "SMB", "HML", "RF"])
    mom = _parse_kf_zip_csv(mom_resp.content, ["Mom"])
    merged = pd.merge(ff3, mom, on="date", how="left")
    merged = merged[merged["date"] >= pd.Timestamp(start_date)].sort_values("date").reset_index(drop=True)
    merged["source"] = "kenneth_french_csv"
    return merged


def _atomic_write_parquet(df: pd.DataFrame, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(target.suffix + ".tmp")
    df.to_parquet(tmp_path, index=False, engine="pyarrow")
    os.replace(tmp_path, target)


def verify_research_lake(lake_dir: Path = DEFAULT_LAKE_DIR) -> Dict[str, Any]:
    """Validate monotonic dates, unique keys, source purity, and positive prices."""
    etf_path = lake_dir / "etf_daily.parquet"
    macro_path = lake_dir / "macro_daily.parquet"
    ff_path = lake_dir / "ff_factors_daily.parquet"

    errors: List[str] = []
    summary: Dict[str, Any] = {"lake_dir": str(lake_dir), "ok": False}

    for p in (etf_path, macro_path, ff_path):
        if not p.exists():
            errors.append(f"Missing required lake file: {p}")
    if errors:
        summary["errors"] = errors
        return summary

    # 1. etf_daily.parquet
    etf = pd.read_parquet(etf_path)
    required_etf_cols = {"date", "symbol", "open", "high", "low", "close", "volume"}
    missing_etf_cols = sorted(required_etf_cols - set(etf.columns))
    if missing_etf_cols:
        errors.append(f"etf_daily missing columns: {missing_etf_cols}")
    else:
        etf["date"] = pd.to_datetime(etf["date"])
        dup_cnt = int(etf.duplicated(subset=["date", "symbol"]).sum())
        if dup_cnt > 0:
            errors.append(f"etf_daily has {dup_cnt} duplicate (date, symbol) keys.")

        symbols_present = set(etf["symbol"].astype(str).str.upper().unique())
        missing_syms = sorted(set(ETF_UNIVERSE) - symbols_present)
        if missing_syms:
            errors.append(f"etf_daily missing ETF symbols: {missing_syms}")

        if "source" in etf.columns:
            sources = sorted(etf["source"].dropna().astype(str).unique().tolist())
            if sources != ["alpaca_sip"]:
                errors.append(f"etf_daily violates single-source purity: {sources}")
        else:
            sources = []

        non_mono_syms: List[str] = []
        for sym, grp in etf.groupby("symbol", sort=True):
            if not grp["date"].is_monotonic_increasing or not grp["date"].is_unique:
                non_mono_syms.append(str(sym))
        if non_mono_syms:
            errors.append(f"etf_daily dates not strictly monotonic increasing for: {non_mono_syms}")

        price_cols = ["open", "high", "low", "close"]
        px_vals = etf[price_cols].to_numpy(dtype=float)
        non_pos_px = int((~np.isfinite(px_vals) | (px_vals <= 0.0)).sum())
        if non_pos_px > 0:
            errors.append(f"etf_daily has {non_pos_px} non-positive or non-finite OHLC prices.")

        neg_vol = int((~np.isfinite(etf["volume"].to_numpy(dtype=float)) | (etf["volume"].to_numpy(dtype=float) < 0.0)).sum())
        if neg_vol > 0:
            errors.append(f"etf_daily has {neg_vol} negative or non-finite volume values.")

        summary["etf_daily"] = {
            "rows": int(len(etf)),
            "symbols": int(len(symbols_present)),
            "date_min": str(etf["date"].min())[:10],
            "date_max": str(etf["date"].max())[:10],
            "duplicate_keys": dup_cnt,
            "non_positive_prices": non_pos_px,
            "sources": sources,
            "file_bytes": int(etf_path.stat().st_size),
        }

    # 2. macro_daily.parquet
    macro = pd.read_parquet(macro_path)
    required_macro_cols = {"date", "DGS3MO", "VIXCLS"}
    missing_macro_cols = sorted(required_macro_cols - set(macro.columns))
    if missing_macro_cols:
        errors.append(f"macro_daily missing columns: {missing_macro_cols}")
    else:
        macro["date"] = pd.to_datetime(macro["date"])
        m_dup = int(macro.duplicated(subset=["date"]).sum())
        if m_dup > 0:
            errors.append(f"macro_daily has {m_dup} duplicate date keys.")
        if not macro["date"].is_monotonic_increasing:
            errors.append("macro_daily dates are not monotonic increasing.")
        vix_valid = macro["VIXCLS"].dropna().to_numpy(dtype=float)
        vix_bad = int((~np.isfinite(vix_valid) | (vix_valid <= 0.0)).sum())
        if vix_bad > 0:
            errors.append(f"macro_daily has {vix_bad} non-positive or non-finite VIXCLS values.")
        if len(vix_valid) == 0:
            errors.append("macro_daily VIXCLS is entirely empty.")
        dgs_valid = macro["DGS3MO"].dropna().to_numpy(dtype=float)
        if len(dgs_valid) == 0 or not np.all(np.isfinite(dgs_valid)):
            errors.append("macro_daily DGS3MO is empty or contains non-finite values.")
        t10y2y_non_null = 0
        if "T10Y2Y" in macro.columns:
            t10y2y_valid = macro["T10Y2Y"].dropna().to_numpy(dtype=float)
            if len(t10y2y_valid) == 0 or not np.all(np.isfinite(t10y2y_valid)):
                errors.append("macro_daily T10Y2Y is empty or contains non-finite values.")
            t10y2y_non_null = int(macro["T10Y2Y"].notna().sum())
        summary["macro_daily"] = {
            "rows": int(len(macro)),
            "date_min": str(macro["date"].min())[:10],
            "date_max": str(macro["date"].max())[:10],
            "duplicate_dates": m_dup,
            "dgs3mo_non_null": int(macro["DGS3MO"].notna().sum()),
            "vixcls_non_null": int(macro["VIXCLS"].notna().sum()),
            "t10y2y_non_null": t10y2y_non_null,
            "vixcls_non_positive": vix_bad,
            "file_bytes": int(macro_path.stat().st_size),
        }

    # 3. ff_factors_daily.parquet
    ff = pd.read_parquet(ff_path)
    required_ff_cols = {"date", "Mkt-RF", "SMB", "HML", "RF", "Mom"}
    missing_ff_cols = sorted(required_ff_cols - set(ff.columns))
    if missing_ff_cols:
        errors.append(f"ff_factors_daily missing columns: {missing_ff_cols}")
    else:
        ff["date"] = pd.to_datetime(ff["date"])
        f_dup = int(ff.duplicated(subset=["date"]).sum())
        if f_dup > 0:
            errors.append(f"ff_factors_daily has {f_dup} duplicate date keys.")
        if not ff["date"].is_monotonic_increasing:
            errors.append("ff_factors_daily dates are not monotonic increasing.")
        core_vals = ff[["Mkt-RF", "SMB", "HML", "RF"]].to_numpy(dtype=float)
        if not np.all(np.isfinite(core_vals)):
            errors.append("ff_factors_daily has NaN or non-finite values in Mkt-RF/SMB/HML/RF.")
        rf_median = float(np.median(np.abs(ff["RF"].to_numpy(dtype=float))))
        if rf_median >= 0.01:
            errors.append(f"ff_factors_daily RF median {rf_median} looks like percent instead of decimal.")
        summary["ff_factors_daily"] = {
            "rows": int(len(ff)),
            "date_min": str(ff["date"].min())[:10],
            "date_max": str(ff["date"].max())[:10],
            "duplicate_dates": f_dup,
            "mom_non_null": int(ff["Mom"].notna().sum()),
            "rf_median_daily": round(rf_median, 6),
            "file_bytes": int(ff_path.stat().st_size),
        }

    summary["errors"] = errors
    summary["ok"] = len(errors) == 0
    return summary


def build_research_lake(
    lake_dir: Path = DEFAULT_LAKE_DIR,
    *,
    start_date: str = DEFAULT_START_DATE,
    end_date: Optional[str] = None,
) -> Dict[str, Any]:
    with httpx.Client(timeout=30.0) as client:
        etf_df = fetch_alpaca_sip_daily_bars(ETF_UNIVERSE, start_date=start_date, end_date=end_date, client=client)
        _atomic_write_parquet(etf_df, lake_dir / "etf_daily.parquet")

        macro_df = fetch_macro_daily(start_date=start_date, client=client)
        _atomic_write_parquet(macro_df, lake_dir / "macro_daily.parquet")

        ff_df = fetch_ff_factors_daily(start_date=start_date, client=client)
        _atomic_write_parquet(ff_df, lake_dir / "ff_factors_daily.parquet")

    return verify_research_lake(lake_dir)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Build or verify the single-source $0 Parquet research lake.")
    parser.add_argument("--lake-dir", default=str(DEFAULT_LAKE_DIR), help="Target directory for parquet files.")
    parser.add_argument("--start", default=DEFAULT_START_DATE, help="Start date (YYYY-MM-DD).")
    parser.add_argument("--end", default=None, help="Optional end date (YYYY-MM-DD).")
    parser.add_argument("--verify", action="store_true", help="Verify existing parquet files without downloading.")
    args = parser.parse_args(argv)

    lake_dir = Path(args.lake_dir)
    if args.verify:
        result = verify_research_lake(lake_dir)
    else:
        result = build_research_lake(lake_dir, start_date=args.start, end_date=args.end)

    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
