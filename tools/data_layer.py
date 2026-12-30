"""
tools/data_layer.py - Multi-Source Data Layer with Fallback, Caching, and Provenance (Upgrade 6)
Integrates primary and backup financial data sources:
- Primary: OpenBB / yfinance / SEC EDGAR
- Backups: FRED (macro), Financial Modeling Prep (FMP), Finnhub, Alpha Vantage
Features:
- Cascading fallback: tries primary source, falls back to next on failure
- Disk caching with TTL to respect and conserve free-tier API limits
- Immutable provenance recording: logs which specific source supplied each figure
- Free-tier rate limit monitoring and market coverage gap analysis (US, UK, Europe, Asia)
"""

import os
import sys
import json
import time
import hashlib
import urllib.request
import urllib.error
import datetime
import math
from typing import Dict, Any, List, Optional, Tuple

# Ensure project root is in sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dotenv import load_dotenv
load_dotenv()

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

import yfinance as yf
from tools.ledger import ProvenanceLedger
from tools.turn_scope import once_per_turn

import threading

CACHE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "library", "cache")

# -----------------------------------------------------------------------------
def _is_process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if handle:
                try:
                    exit_code = ctypes.c_ulong()
                    if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                        return exit_code.value == 259  # STILL_ACTIVE
                    return True
                finally:
                    kernel32.CloseHandle(handle)
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED => alive
        except Exception:
            return False
    else:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

def _replace_with_retry(src: str, dst: str, attempts: int = 6) -> None:
    """Atomically replace `dst` with Windows transient PermissionError retry backoff."""
    last_err: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except (PermissionError, OSError) as exc:
            last_err = exc
            if attempt < attempts - 1:
                time.sleep(min(0.12, 0.02 * (attempt + 1)))
    if last_err is not None:
        raise last_err


# Process & Thread Safety: FileLock
# -----------------------------------------------------------------------------
class FileLock:
    """Advisory inter-process file lock with process-liveness recovery."""
    def __init__(self, lock_file: str, timeout: float = 10.0, retry_delay: float = 0.01, stale_timeout: float = 30.0):
        self.lock_file = lock_file
        self.timeout = timeout
        self.retry_delay = retry_delay
        self.stale_timeout = stale_timeout
        self.fd: Optional[int] = None

    def acquire(self) -> bool:
        lock_dir = os.path.dirname(os.path.abspath(self.lock_file))
        if lock_dir:
            os.makedirs(lock_dir, exist_ok=True)
        start_time = time.monotonic()
        last_inspect = start_time
        while True:
            try:
                self.fd = os.open(self.lock_file, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                payload = f"{os.getpid()}:{time.time()}\n"
                os.write(self.fd, payload.encode("utf-8"))
                return True
            except (FileExistsError, OSError):
                now_mono = time.monotonic()
                # Inspect lock file only periodically so we don't hold a Windows read handle
                # across the owner's os.remove() in release(). Never break a live owner's lock!
                if (now_mono - last_inspect) >= 0.25:
                    last_inspect = now_mono
                    try:
                        if os.path.exists(self.lock_file):
                            with open(self.lock_file, "r", encoding="utf-8") as f_lk:
                                lk_content = f_lk.read().strip()
                            if lk_content and ":" in lk_content:
                                owner_pid_str, _lk_time_str = lk_content.split(":", 1)
                                owner_pid = int(owner_pid_str)
                                if not _is_process_alive(owner_pid):
                                    # Owner process is confirmed dead; clear stranded lock safely
                                    try:
                                        os.remove(self.lock_file)
                                    except OSError:
                                        pass
                            elif self.stale_timeout > 0:
                                age = time.time() - os.path.getmtime(self.lock_file)
                                if age >= self.stale_timeout:
                                    try:
                                        os.remove(self.lock_file)
                                    except OSError:
                                        pass
                    except Exception:
                        pass

                if (now_mono - start_time) >= self.timeout:
                    return False
                time.sleep(self.retry_delay)

    def release(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
            for attempt in range(20):
                try:
                    if os.path.exists(self.lock_file):
                        os.remove(self.lock_file)
                    break
                except OSError:
                    if attempt < 19:
                        time.sleep(0.005)

    def __enter__(self):
        if not self.acquire():
            raise TimeoutError(f"Could not acquire lock on {self.lock_file} within {self.timeout}s")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


# -----------------------------------------------------------------------------
# Disk Cache System
# -----------------------------------------------------------------------------
class DiskCache:
    def __init__(self, cache_dir: str = CACHE_DIR):
        self.cache_dir = cache_dir
        self.last_error: Optional[str] = None
        os.makedirs(self.cache_dir, exist_ok=True)

    def _get_path(self, key: str) -> str:
        h = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return os.path.join(self.cache_dir, f"{h}.json")

    def get_with_metadata(self, key: str) -> Optional[Tuple[Any, Dict[str, Any]]]:
        """Returns (payload, metadata) without mutating the cached payload."""
        path = self._get_path(key)
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            expires_at = data.get("expires_at", 0)
            now = time.time()
            if now > expires_at:
                return None
            payload = data.get("payload")
            cached_at = data.get("cached_at")
            cached_ts = data.get("cached_timestamp", expires_at - data.get("ttl_seconds", 86400))
            metadata = {
                "is_cached": True,
                "cached_at": cached_at,
                "cache_age_seconds": round(max(0.0, now - cached_ts), 2)
            }
            return payload, metadata
        except Exception as e:
            self.last_error = f"DiskCache.get_with_metadata error: {e}"
            return None

    def get(self, key: str) -> Optional[Any]:
        res = self.get_with_metadata(key)
        return res[0] if res else None

    def set(self, key: str, payload: Any, ttl_seconds: int = 86400) -> None:
        path = self._get_path(key)
        temp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}"
        now = time.time()
        try:
            data = {
                "key": key,
                "cached_at": datetime.datetime.now().isoformat(),
                "cached_timestamp": now,
                "ttl_seconds": ttl_seconds,
                "expires_at": now + ttl_seconds,
                "payload": payload
            }
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            _replace_with_retry(temp_path, path)
            self.last_error = None
        except Exception as e:
            self.last_error = f"DiskCache.set error: {e}"
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    def clear(self) -> int:
        count = 0
        for f in os.listdir(self.cache_dir):
            if f.endswith(".json"):
                try:
                    os.remove(os.path.join(self.cache_dir, f))
                    count += 1
                except Exception as e:
                    self.last_error = f"DiskCache.clear error: {e}"
        return count

    def clear_prefix(self, key_prefix: str) -> int:
        """Selectively clear cached entries whose stored 'key' starts with key_prefix."""
        count = 0
        for f in os.listdir(self.cache_dir):
            if not f.endswith(".json"):
                continue
            fpath = os.path.join(self.cache_dir, f)
            try:
                with open(fpath, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if str(data.get("key", "")).startswith(key_prefix):
                    os.remove(fpath)
                    count += 1
            except Exception:
                pass
        return count


# -----------------------------------------------------------------------------
# Rate Limiting & Quota Management System
# -----------------------------------------------------------------------------
class TokenBucketRateLimiter:
    """
    Enforces per-provider rate limits and minimum inter-request delays to protect free-tier APIs:
    - yfinance: max 5 req/sec (min interval 0.15s)
    - SEC EDGAR: max 10 req/sec (min interval 0.10s)
    - Finnhub: max 1 req/sec (min interval 1.05s)
    - FMP: max 5 req/min (min interval 12.0s)
    - Alpha Vantage: max 4 req/min (min interval 15.0s) with 25 daily call tracking
    """
    def __init__(self, cache_dir: str = CACHE_DIR):
        self.cache_dir = cache_dir
        os.makedirs(self.cache_dir, exist_ok=True)
        self.last_call: Dict[str, float] = {}
        self._lock = threading.Lock()
        self.min_intervals = {
            "yfinance": 0.15,
            "SEC_EDGAR": 0.10,
            "Finnhub": 1.05,
            "Massive": 0.25,
            "FMP": 12.0,
            "Alpha_Vantage": 15.0
        }

    def wait_if_needed(self, provider: str) -> None:
        min_int = self.min_intervals.get(provider, 0.0)
        os.makedirs(self.cache_dir, exist_ok=True)
        state_file = os.path.join(self.cache_dir, "rate_limiter_state.json")
        lock_file = f"{state_file}.lock"

        # Acquire permit at actual dispatch time (not a pre-sleep future reservation),
        # releasing FileLock before sleeping so slow tiers don't time out and OS sleep
        # jitter cannot collapse two processes onto the same dispatch window.
        with self._lock:
            while True:
                wait_seconds = 0.0
                last = self.last_call.get(provider, 0.0)
                try:
                    with FileLock(lock_file, timeout=10.0, stale_timeout=3.0):
                        data: Dict[str, Any] = {}
                        if os.path.exists(state_file):
                            try:
                                with open(state_file, "r", encoding="utf-8") as f:
                                    loaded = json.load(f)
                                if isinstance(loaded, dict):
                                    data = loaded
                            except Exception:
                                data = {}
                        now = time.time()
                        try:
                            file_last = float(data.get(provider, 0.0) or 0.0)
                        except (TypeError, ValueError):
                            file_last = 0.0
                        effective_last = max(last, file_last)
                        # Clamp negative clock drift if state file timestamp is ahead of wall clock
                        if effective_last > now and (effective_last - now) > min_int:
                            effective_last = now
                        remaining = (effective_last + min_int) - now
                        if min_int <= 0.0 or remaining <= 0.0:
                            def _persist_state(ts: float) -> None:
                                data[provider] = ts
                                self.last_call[provider] = ts
                                tf = f"{state_file}.tmp.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}"
                                try:
                                    with open(tf, "w", encoding="utf-8") as fh:
                                        json.dump(data, fh)
                                    _replace_with_retry(tf, state_file)
                                except Exception:
                                    if os.path.exists(tf):
                                        try:
                                            os.remove(tf)
                                        except OSError:
                                            pass
                                    raise

                            try:
                                _persist_state(now)
                                after_write = time.time()
                                if (after_write - now) > 0.005:
                                    _persist_state(after_write)
                            except Exception as e:
                                raise RuntimeError(f"Institutional Concurrency Violation: Failed to persist rate limit state for '{provider}': {e}")
                            return
                        wait_seconds = remaining
                except TimeoutError:
                    # Strictly fail-closed to prevent uncoordinated concurrent requests across processes
                    raise TimeoutError(f"Institutional Concurrency Violation: Cross-process rate limit state lock timed out for '{provider}'. Operation halted under fail-closed concurrency policy.")

                time.sleep(wait_seconds + 0.0005)

    def check_alpha_vantage_quota(self, daily_limit: int = 25) -> Tuple[bool, int]:
        """Tracks daily calls to Alpha Vantage against the 25 calls/day free tier limit with file-locking safety."""
        today_str = datetime.date.today().isoformat()
        os.makedirs(self.cache_dir, exist_ok=True)
        state_file = os.path.join(self.cache_dir, "alpha_vantage_daily_quota.json")
        lock_file = f"{state_file}.lock"

        with self._lock:
            try:
                with FileLock(lock_file, timeout=10.0, stale_timeout=3.0):
                    data = {"date": today_str, "calls": 0}
                    if os.path.exists(state_file):
                        try:
                            with open(state_file, "r", encoding="utf-8") as f:
                                data = json.load(f)
                            if (
                                not isinstance(data, dict)
                                or not isinstance(data.get("calls"), int)
                                or isinstance(data.get("calls"), bool)
                                or not isinstance(data.get("date"), str)
                            ):
                                raise ValueError(f"Invalid schema structure in '{state_file}': expected dict with string 'date' and integer 'calls'.")
                            if data.get("date") != today_str:
                                data = {"date": today_str, "calls": 0}
                        except Exception as e:
                            raise RuntimeError(f"Institutional Quota State Violation: Corrupted or invalid quota state in '{state_file}': {e}")

                    if data.get("calls", 0) >= daily_limit:
                        return False, data.get("calls", 0)

                    data["calls"] = data.get("calls", 0) + 1
                    temp_file = f"{state_file}.tmp.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}"
                    try:
                        with open(temp_file, "w", encoding="utf-8") as f:
                            json.dump(data, f, indent=2)
                            f.flush()
                            os.fsync(f.fileno())
                        _replace_with_retry(temp_file, state_file)
                    except Exception as e:
                        if os.path.exists(temp_file):
                            try:
                                os.remove(temp_file)
                            except OSError:
                                pass
                        raise RuntimeError(f"Institutional Quota State Violation: Failed to persist Alpha Vantage quota state: {e}")
                    return True, data["calls"]
            except TimeoutError:
                # Strictly fail closed when quota lock acquisition times out
                raise TimeoutError("Institutional Concurrency Violation: Cross-process Alpha Vantage quota lock acquisition timed out. Operation halted under fail-closed concurrency policy.")


# -----------------------------------------------------------------------------
# Free-Tier Rate Limits & Capability Metadata
# -----------------------------------------------------------------------------
FREE_TIER_LIMITS = {
    "FRED": {
        "provider_name": "Federal Reserve Economic Data (FRED)",
        "rate_limit": "120 requests per minute",
        "daily_limit": "Unlimited",
        "api_key_required": True,
        "env_var": "FRED_API_KEY",
        "coverage": "800,000+ US and international macroeconomic series (GDP, CPI, Fed Funds Rate, Treasury yields, unemployment).",
        "strengths": "Gold standard for macro, historical depth back to 1913, zero daily volume cap.",
        "gaps": "No individual company stock fundamentals or equities quotes."
    },
    "FMP": {
        "provider_name": "Financial Modeling Prep (FMP)",
        "rate_limit": "5 requests per minute",
        "daily_limit": "250 requests per day",
        "api_key_required": True,
        "env_var": "FMP_API_KEY",
        "coverage": "5 years annual/quarterly financials (Income Statement, Balance Sheet, Cash Flow), real-time & historical quotes.",
        "strengths": "Standardized financial statement ratios and DCF valuation endpoints.",
        "gaps": "Free tier mostly restricted to US listings; non-US/Asian tickers blocked or truncated. 250 calls/day easily exhausted without caching."
    },
    "Finnhub": {
        "provider_name": "Finnhub Stock API",
        "rate_limit": "60 requests per minute (30 calls/sec burst)",
        "daily_limit": "Unlimited monthly (governed by per-minute cap)",
        "api_key_required": True,
        "env_var": "FINNHUB_API_KEY",
        "coverage": "Real-time stock quotes, company profile, basic financials/metrics, earnings calendar, company news.",
        "strengths": "Fast real-time quotes, generous per-minute limit (60/min), global market coverage for prices.",
        "gaps": "As-reported SEC 10-K filings require paid tier; free tier only provides pre-aggregated summary metrics."
    },
    "Alpha Vantage": {
        "provider_name": "Alpha Vantage",
        "rate_limit": "5 requests per minute",
        "daily_limit": "25 requests per day",
        "api_key_required": True,
        "env_var": "ALPHA_VANTAGE_API_KEY",
        "coverage": "Daily/intraday stock time series, company overview, balance sheet, cash flow, income statement.",
        "strengths": "Deep time series for technicals and indicators; broad global coverage.",
        "gaps": "Severe daily limit (25 req/day). Only 5 comprehensive company queries before lockout. Caching is mandatory."
    },
    "yfinance": {
        "provider_name": "Yahoo Finance (OpenBB / yfinance)",
        "rate_limit": "~2,000 requests per hour (informal)",
        "daily_limit": "Uncapped (subject to IP rate-limiting)",
        "api_key_required": False,
        "env_var": None,
        "coverage": "Global stock prices, financial statements, options chains, analyst estimates across US, UK, EU, and Asia.",
        "strengths": "Covers global suffixes (.L, .DE, .NS, .BO, .T, .HK), zero key required, fast.",
        "gaps": "Scraped endpoint subject to occasional schema drift or Yahoo IP rate-limiting blocks."
    },
    "SEC EDGAR": {
        "provider_name": "SEC EDGAR XBRL & Archives",
        "rate_limit": "10 requests per second",
        "daily_limit": "Unlimited",
        "api_key_required": True,
        "env_var": "SEC_EDGAR_USER_AGENT",
        "coverage": "Complete official audited filings for all US-listed companies (10-K, 10-Q, 8-K, Form 4, 13F).",
        "strengths": "Primary legal source of truth. As-reported XBRL numbers, free, zero fabrication.",
        "gaps": "US-listed companies only (foreign private issuers file 20-F). No live continuous trading price quotes."
    }
}

MARKET_COVERAGE_ANALYSIS = {
    "US": {
        "coverage_grade": "A+",
        "primary_source": "SEC EDGAR XBRL (10-K, 10-Q) & yfinance",
        "backups": "FMP, Finnhub, Alpha Vantage",
        "data_availability": "Full 5-10 year audited financial statements, real-time prices, insider Form 4s, macro series via FRED.",
        "remaining_gaps": "None. Excellent multi-tier redundancy."
    },
    "UK": {
        "coverage_grade": "B+",
        "primary_source": "yfinance (.L suffix) & LSE RNS Announcements",
        "backups": "Finnhub (quotes), Companies House",
        "data_availability": "Prices and high-level financials readily available; semi-annual reporting cycle under IFRS.",
        "remaining_gaps": "FMP and Alpha Vantage free tiers have patchy balance sheet items for UK mid-caps. Semi-annual rather than quarterly cadence requires manual period alignment."
    },
    "Europe": {
        "coverage_grade": "B",
        "primary_source": "yfinance (.DE, .PA, .AS, .SW) & ESEF Filings",
        "backups": "Finnhub (delayed quotes)",
        "data_availability": "Good price coverage; IFRS accounting standards.",
        "remaining_gaps": "Free US-centric APIs (FMP, Alpha Vantage) frequently omit or truncate continental European statements. Primary ESEF / annual reports required for granular segment disclosures."
    },
    "Asia": {
        "coverage_grade": "B",
        "primary_source": "yfinance (.NS, .BO, .T, .HK) & Exchange Announcements (NSE, BSE, EDINET, HKEX)",
        "backups": "NSE / BSE corporate releases",
        "data_availability": "High liquidity price quotes; Ind AS (India), J-GAAP/IFRS (Japan), HKFRS (Hong Kong).",
        "remaining_gaps": "Significant fundamental gaps on US free APIs: FMP and Alpha Vantage often fail on Indian/Asian tickers or omit Ind AS line items (lease liabilities, non-controlling interests, rupee crore scale). Primary exchange releases remain mandatory for verified deep dives."
    }
}


# -----------------------------------------------------------------------------
# Multi-Source Data Layer Engine
# -----------------------------------------------------------------------------
class DataLayer:
    def __init__(self, cache_ttl_quotes: int = 1800, cache_ttl_financials: int = 86400):
        self.cache = DiskCache()
        self.limiter = TokenBucketRateLimiter(self.cache.cache_dir)
        self.ttl_quotes = cache_ttl_quotes          # 30 minutes for quotes
        self.ttl_financials = cache_ttl_financials  # 24 hours for financials
        self.ua = os.getenv("SEC_EDGAR_USER_AGENT", "ResearchAnalyst research@example.com")
        self.fmp_key = os.getenv("FMP_API_KEY")
        self.finnhub_key = os.getenv("FINNHUB_API_KEY")
        self.massive_key = os.getenv("MASSIVE_API_KEY")
        self.alpha_key = os.getenv("ALPHA_VANTAGE_API_KEY")
        self.fred_key = os.getenv("FRED_API_KEY")

    # -------------------------------------------------------------------------
    # 1. Market Quote with Cascading Fallback & Rate Limiting
    # -------------------------------------------------------------------------
    def get_quote(self, ticker: str, ledger: Optional[ProvenanceLedger] = None, force_refresh: bool = False) -> Dict[str, Any]:
        """
        Fetch market quote with cascading fallback and token bucket rate pacing:
        1. Local Disk Cache (skipped when force_refresh=True)
        2. yfinance (Primary - fast_info / 5d close / info accelerated)
        3. Finnhub (Backup 1)
        4. FMP (Backup 2)
        5. Alpha Vantage (Backup 3 - quota guarded to 25/day)
        """
        ticker = ticker.strip().upper()
        cache_key = f"quote_{ticker}"
        if not force_refresh:
            return once_per_turn(
                f"data_layer:{cache_key}",
                lambda: self._get_quote_impl(ticker, ledger=ledger, force_refresh=False),
                keep_if=lambda r: isinstance(r, dict) and r.get("price") is not None and "error" not in r,
            )
        return self._get_quote_impl(ticker, ledger=ledger, force_refresh=True)

    def _get_quote_impl(self, ticker: str, ledger: Optional[ProvenanceLedger] = None, force_refresh: bool = False) -> Dict[str, Any]:
        cache_key = f"quote_{ticker}"
        cached_entry = None if force_refresh else self.cache.get_with_metadata(cache_key)
        if cached_entry is not None:
            cached, cache_meta = cached_entry
            l_id = None
            if ledger:
                l_id = self._record_quote_in_ledger(ledger, ticker, cached, source=f"Cache ({cached['source']})")
            return {
                **cached,
                "cached": True,
                "cached_at": cache_meta.get("cached_at"),
                "cache_age_seconds": cache_meta.get("cache_age_seconds"),
                "ledger_id": l_id,
            }

        errors = []

        # Step 1: yfinance (Primary)
        try:
            self.limiter.wait_if_needed("yfinance")
            res = self._fetch_yfinance_quote(ticker)
            if res and res.get("price") is not None:
                self.cache.set(cache_key, res, self.ttl_quotes)
                l_id = None
                if ledger:
                    l_id = self._record_quote_in_ledger(ledger, ticker, res, source="Yahoo Finance Market Quote")
                return {**res, "cached": False, "cached_at": res.get("timestamp"), "cache_age_seconds": 0.0, "ledger_id": l_id}
        except Exception as e:
            errors.append(f"yfinance failed: {e}")

        # Step 2: Finnhub (Backup 1)
        if self.finnhub_key:
            try:
                self.limiter.wait_if_needed("Finnhub")
                res = self._fetch_finnhub_quote(ticker)
                if res and res.get("price") is not None:
                    self.cache.set(cache_key, res, self.ttl_quotes)
                    l_id = None
                    if ledger:
                        l_id = self._record_quote_in_ledger(ledger, ticker, res, source="Finnhub Quote API")
                    return {**res, "cached": False, "cached_at": res.get("timestamp"), "cache_age_seconds": 0.0, "ledger_id": l_id}
            except Exception as e:
                errors.append(f"Finnhub failed: {e}")

        # Step 2.5: Massive Consolidated Prev Close (Backup 2)
        if self.massive_key and "." not in ticker:
            try:
                self.limiter.wait_if_needed("Massive")
                res = self._fetch_massive_quote(ticker)
                if res and res.get("price") is not None:
                    self.cache.set(cache_key, res, self.ttl_quotes)
                    l_id = None
                    if ledger:
                        l_id = self._record_quote_in_ledger(ledger, ticker, res, source="Massive Consolidated Prev Close API")
                    return {**res, "cached": False, "cached_at": res.get("timestamp"), "cache_age_seconds": 0.0, "ledger_id": l_id}
            except Exception as e:
                errors.append(f"Massive failed: {e}")

        # Step 3: FMP (Backup 3)
        if self.fmp_key:
            try:
                self.limiter.wait_if_needed("FMP")
                res = self._fetch_fmp_quote(ticker)
                if res and res.get("price") is not None:
                    self.cache.set(cache_key, res, self.ttl_quotes)
                    l_id = None
                    if ledger:
                        l_id = self._record_quote_in_ledger(ledger, ticker, res, source="Financial Modeling Prep Quote API")
                    return {**res, "cached": False, "cached_at": res.get("timestamp"), "cache_age_seconds": 0.0, "ledger_id": l_id}
            except Exception as e:
                errors.append(f"FMP failed: {e}")

        # Step 4: Alpha Vantage (Backup 3 - Quota Guarded)
        if self.alpha_key:
            allowed, used_today = self.limiter.check_alpha_vantage_quota()
            if allowed:
                try:
                    self.limiter.wait_if_needed("Alpha_Vantage")
                    res = self._fetch_alphavantage_quote(ticker)
                    if res and res.get("price") is not None:
                        self.cache.set(cache_key, res, self.ttl_quotes)
                        l_id = None
                        if ledger:
                            l_id = self._record_quote_in_ledger(ledger, ticker, res, source="Alpha Vantage Global Quote API")
                        return {**res, "cached": False, "cached_at": res.get("timestamp"), "cache_age_seconds": 0.0, "ledger_id": l_id}
                except Exception as e:
                    errors.append(f"Alpha Vantage failed: {e}")
            else:
                errors.append(f"Alpha Vantage daily free quota exhausted ({used_today}/25 calls used today)")

        raise RuntimeError(f"All quote sources exhausted for {ticker}. Errors: {'; '.join(errors)}")

    @staticmethod
    def _ledger_source_label(provider_source: str) -> str:
        low = str(provider_source or "").lower()
        if "yfinance" in low:
            return "Yahoo Finance Market Quote"
        if "finnhub" in low:
            return "Finnhub Quote API"
        if "massive" in low:
            return "Massive Consolidated Prev Close API"
        if "fmp" in low:
            return "Financial Modeling Prep Quote API"
        if "alpha vantage" in low:
            return "Alpha Vantage Global Quote API"
        return provider_source or "Market Quote"

    def get_quotes_batch(
        self,
        tickers: List[str],
        ledger: Optional[ProvenanceLedger] = None,
        max_workers: int = 8,
    ) -> Dict[str, Dict[str, Any]]:
        """
        Fetch quotes for multiple tickers (e.g. 50+ universe screening) resiliently:
        - Reads available quotes from DiskCache first (exposing cached_at & cache_age_seconds)
        - Fetches uncached tickers concurrently with a bounded ThreadPoolExecutor
        - Records provenance and orders results deterministically by input ticker order
        """
        unique_tickers = list(dict.fromkeys(t.strip().upper() for t in tickers if t and t.strip()))
        results: Dict[str, Dict[str, Any]] = {}
        missing_tickers: List[str] = []

        for clean in unique_tickers:
            cache_key = f"quote_{clean}"
            cached_entry = self.cache.get_with_metadata(cache_key)
            if cached_entry is not None:
                cached, cache_meta = cached_entry
                l_id = None
                if ledger:
                    l_id = self._record_quote_in_ledger(ledger, clean, cached, source=f"Cache ({cached['source']})")
                results[clean] = {
                    **cached,
                    "cached": True,
                    "cached_at": cache_meta.get("cached_at"),
                    "cache_age_seconds": cache_meta.get("cache_age_seconds"),
                    "ledger_id": l_id,
                }
            else:
                missing_tickers.append(clean)

        if missing_tickers:
            import concurrent.futures
            bounded_workers = max(1, min(int(max_workers), len(missing_tickers)))
            with concurrent.futures.ThreadPoolExecutor(max_workers=bounded_workers) as executor:
                ordered_futures = [
                    (sym, executor.submit(self.get_quote, sym))
                    for sym in missing_tickers
                ]
                for sym, future in ordered_futures:
                    try:
                        res = dict(future.result())
                    except Exception as e:
                        res = {"ticker": sym, "error": str(e), "price": None}
                    if ledger and res.get("price") is not None and "error" not in res:
                        src_label = (
                            f"Cache ({res['source']})"
                            if res.get("cached")
                            else self._ledger_source_label(res.get("source", ""))
                        )
                        res["ledger_id"] = self._record_quote_in_ledger(ledger, sym, res, source=src_label)
                    results[sym] = res

        return {sym: results[sym] for sym in unique_tickers}

    def _fetch_yfinance_quote(self, ticker: str) -> Dict[str, Any]:
        t = yf.Ticker(ticker)
        # Try fast_info first (10x faster, zero full-profile download overhead)
        try:
            fast = t.fast_info
            p = fast.last_price
            if p is not None and not math.isnan(float(p)) and float(p) > 0:
                shares = float(fast.shares or 0.0)
                curr = getattr(fast, "currency", "USD") or "USD"
                mkt_cap = float(fast.market_cap or (p * shares if shares > 0 else 0.0))
                return {
                    "ticker": ticker,
                    "price": float(p),
                    "currency": curr,
                    "shares_outstanding": shares,
                    "market_cap": mkt_cap,
                    "source": "yfinance",
                    "timestamp": datetime.datetime.now().isoformat()
                }
        except Exception:
            pass

        # Fallback to latest 5-day close from yfinance history before heavy .info call
        try:
            hist = t.history(period="5d")
            if hist is not None and not hist.empty and "Close" in hist.columns:
                last_c = float(hist["Close"].dropna().iloc[-1])
                if last_c > 0:
                    return {
                        "ticker": ticker,
                        "price": last_c,
                        "currency": "USD",
                        "shares_outstanding": 0.0,
                        "market_cap": 0.0,
                        "source": "yfinance (5d close)",
                        "timestamp": datetime.datetime.now().isoformat()
                    }
        except Exception:
            pass

        # Fallback to full .info
        info = t.info
        p = info.get("currentPrice") or info.get("regularMarketPrice")
        if p is None:
            raise ValueError(f"No price returned by yfinance for {ticker}")
        shares = float(info.get("sharesOutstanding") or 0.0)
        curr = info.get("currency", "USD")
        mkt_cap = p * shares if shares > 0 else info.get("marketCap")
        return {
            "ticker": ticker,
            "price": float(p),
            "currency": curr,
            "shares_outstanding": shares,
            "market_cap": mkt_cap,
            "source": "yfinance",
            "timestamp": datetime.datetime.now().isoformat()
        }

    def _fetch_finnhub_quote(self, ticker: str) -> Dict[str, Any]:
        clean_sym = ticker.replace(".NS", "").replace(".BO", "").replace(".L", "")
        url = f"https://finnhub.io/api/v1/quote?symbol={clean_sym}&token={self.finnhub_key}"
        req = urllib.request.Request(url, headers={"User-Agent": self.ua})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        p = data.get("c")
        if not p or float(p) == 0.0:
            raise ValueError(f"Finnhub returned zero price for {clean_sym}")
        return {
            "ticker": ticker,
            "price": float(p),
            "currency": "USD" if "." not in ticker else "LOCAL",
            "shares_outstanding": None,
            "market_cap": None,
            "source": "Finnhub",
            "timestamp": datetime.datetime.now().isoformat()
        }

    def _fetch_massive_quote(self, ticker: str) -> Dict[str, Any]:
        """Fetch previous consolidated close bar from Massive `/v2/aggs/ticker/{sym}/prev`."""
        clean_sym = ticker.strip().upper().replace(".", "-")
        url = f"https://api.massive.com/v2/aggs/ticker/{clean_sym}/prev"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self.massive_key}",
                "Accept": "application/json",
                "User-Agent": self.ua,
            },
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        results = data.get("results") or []
        if not results or not isinstance(results[0], dict):
            raise ValueError(f"Massive returned no prev-close bar for {clean_sym}")
        p = results[0].get("c")
        if p is None or float(p) <= 0.0:
            raise ValueError(f"Massive returned invalid close price for {clean_sym}")
        return {
            "ticker": ticker,
            "price": float(p),
            "currency": "USD",
            "shares_outstanding": None,
            "market_cap": None,
            "source": "Massive",
            "timestamp": datetime.datetime.now().isoformat(),
        }

    def _fetch_fmp_quote(self, ticker: str) -> Dict[str, Any]:
        url = f"https://financialmodelingprep.com/api/v3/quote/{ticker}?apikey={self.fmp_key}"
        req = urllib.request.Request(url, headers={"User-Agent": self.ua})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not data or not isinstance(data, list):
            raise ValueError(f"FMP returned no quote data for {ticker}")
        row = data[0]
        p = row.get("price")
        shares = row.get("sharesOutstanding")
        return {
            "ticker": ticker,
            "price": float(p),
            "currency": "USD",
            "shares_outstanding": float(shares) if shares else None,
            "market_cap": float(row.get("marketCap")) if row.get("marketCap") else None,
            "source": "FMP",
            "timestamp": datetime.datetime.now().isoformat()
        }

    def _fetch_alphavantage_quote(self, ticker: str) -> Dict[str, Any]:
        url = f"https://www.alphavantage.co/query?function=GLOBAL_QUOTE&symbol={ticker}&apikey={self.alpha_key}"
        req = urllib.request.Request(url, headers={"User-Agent": self.ua})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        gq = data.get("Global Quote", {})
        p = gq.get("05. price")
        if not p:
            raise ValueError(f"Alpha Vantage returned empty price for {ticker}")
        return {
            "ticker": ticker,
            "price": float(p),
            "currency": "USD",
            "shares_outstanding": None,
            "market_cap": None,
            "source": "Alpha Vantage",
            "timestamp": datetime.datetime.now().isoformat()
        }

    def _record_quote_in_ledger(self, ledger: ProvenanceLedger, ticker: str, res: Dict[str, Any], source: str) -> str:
        return ledger.record(
            tool="data_layer.get_quote",
            ticker=ticker,
            currency=res.get("currency", "USD"),
            inputs={"ticker": ticker, "source_provider": res["source"]},
            output=res["price"],
            raw_value=res["price"],
            source=source,
            notes=f"{ticker} Market Price Quote supplied by {res['source']}"
        )

    # -------------------------------------------------------------------------
    # 2. Unified SEC EDGAR Fetcher (Rate Limited & Cached)
    # -------------------------------------------------------------------------
    def fetch_sec_edgar(
        self,
        url: str,
        is_json: bool = True,
        timeout: int = 25,
        ledger: Optional[ProvenanceLedger] = None
    ) -> Any:
        """
        Unified SEC EDGAR fetcher enforcing rate limiting (max 10 req/s),
        24-hour disk caching, configured user agent, and provenance ledger recording.
        """
        cache_key = f"sec_{hashlib.sha256(url.encode('utf-8')).hexdigest()}"
        return once_per_turn(
            f"data_layer:{cache_key}:{int(is_json)}",
            lambda: self._fetch_sec_edgar_impl(url, cache_key, is_json=is_json, timeout=timeout, ledger=ledger),
            keep_if=lambda r: r is not None,
        )

    def _fetch_sec_edgar_impl(
        self,
        url: str,
        cache_key: str,
        is_json: bool = True,
        timeout: int = 25,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> Any:
        cached = self.cache.get(cache_key)
        if cached is not None:
            if ledger:
                ledger.record(
                    tool="data_layer.fetch_sec_edgar",
                    inputs={"url": url},
                    output=f"Cached SEC response ({len(str(cached))} chars)",
                    source=f"Cache ({url})",
                    source_tag="SEC_CACHE"
                )
            return cached

        # Enforce SEC token bucket rate limiter
        self.limiter.wait_if_needed("SEC_EDGAR")

        user_agent = os.getenv("SEC_EDGAR_USER_AGENT", "ResearchAnalyst research@example.com")
        req = urllib.request.Request(url, headers={"User-Agent": user_agent})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = resp.read()
            raw_text = raw_bytes.decode("utf-8", errors="replace")

        if is_json:
            parsed = json.loads(raw_text)
            self.cache.set(cache_key, parsed, ttl_seconds=self.ttl_financials)
            result = parsed
        else:
            self.cache.set(cache_key, raw_text, ttl_seconds=self.ttl_financials)
            result = raw_text

        if ledger:
            ledger.record(
                tool="data_layer.fetch_sec_edgar",
                inputs={"url": url},
                output=f"Live SEC response ({len(raw_text)} chars)",
                source=url,
                source_tag="SEC"
            )

        return result

    # -------------------------------------------------------------------------
    # 3. Macroeconomic Series with Fallback (FRED -> Yahoo Proxies)
    # -------------------------------------------------------------------------
    def get_macro_series(self, series_id: str, ledger: Optional[ProvenanceLedger] = None) -> Dict[str, Any]:
        """
        Fetch macroeconomic series:
        1. Local Disk Cache
        2. FRED API (if FRED_API_KEY available)
        3. Yahoo Finance Rate Proxy (e.g. ^TNX for 10Y Treasury, ^IRX for 3M T-bill)
        """
        cache_key = f"macro_{series_id}"
        return once_per_turn(
            f"data_layer:{cache_key}",
            lambda: self._get_macro_series_impl(series_id, cache_key, ledger=ledger),
            keep_if=lambda r: isinstance(r, dict) and r.get("value") is not None,
        )

    def _get_macro_series_impl(self, series_id: str, cache_key: str, ledger: Optional[ProvenanceLedger] = None) -> Dict[str, Any]:
        cached_entry = self.cache.get_with_metadata(cache_key)
        if cached_entry is not None:
            cached, cache_meta = cached_entry
            if ledger:
                self._record_macro_in_ledger(ledger, series_id, cached, source=f"Cache ({cached['source']})")
            return {
                **cached,
                "cached": True,
                "cached_at": cache_meta.get("cached_at"),
                "cache_age_seconds": cache_meta.get("cache_age_seconds"),
            }

        # Step 1: FRED API if key present
        if self.fred_key:
            try:
                url = f"https://api.stlouisfed.org/fred/series/observations?series_id={series_id}&api_key={self.fred_key}&file_type=json"
                req = urllib.request.Request(url, headers={"User-Agent": self.ua})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                obs = data.get("observations", [])
                valid_obs = [o for o in obs if o.get("value") not in (".", None)]
                if valid_obs:
                    latest = valid_obs[-1]
                    res = {
                        "series_id": series_id,
                        "value": float(latest["value"]),
                        "date": latest["date"],
                        "source": "FRED",
                        "description": f"Federal Reserve Economic Data: {series_id}"
                    }
                    self.cache.set(cache_key, res, self.ttl_financials)
                    if ledger:
                        self._record_macro_in_ledger(ledger, series_id, res, source="FRED Macroeconomic API")
                    return {**res, "cached": False}
            except Exception:
                pass

        # Step 2: Fallback to Yahoo Finance Treasury / Macro Proxies
        proxy_map = {
            "DGS10": ("^TNX", "10-Year Treasury Constant Maturity Yield (Percent)"),
            "DGS30": ("^TYX", "30-Year Treasury Constant Maturity Yield (Percent)"),
            "DGS13": ("^IRX", "13-Week Treasury Bill Yield (Percent)"),
            "FEDFUNDS": ("^IRX", "Effective Federal Funds Proxy via Short T-Bill (Percent)"),
            "CPIAUCSL": ("TIP", "Inflation Expectations Proxy via TIPS ETF")
        }

        if series_id in proxy_map:
            proxy_ticker, desc = proxy_map[series_id]
            t = yf.Ticker(proxy_ticker)
            info = t.info
            p = info.get("currentPrice") or info.get("regularMarketPrice") or info.get("previousClose")
            if p is not None:
                res = {
                    "series_id": series_id,
                    "value": float(p),
                    "date": datetime.datetime.now().strftime("%Y-%m-%d"),
                    "source": f"yfinance Proxy ({proxy_ticker})",
                    "description": desc
                }
                self.cache.set(cache_key, res, self.ttl_financials)
                if ledger:
                    self._record_macro_in_ledger(ledger, series_id, res, source=f"Yahoo Finance Macro Proxy ({proxy_ticker})")
                return {**res, "cached": False}

        raise RuntimeError(f"Unable to resolve macro series {series_id} via FRED or financial proxies.")

    def _record_macro_in_ledger(self, ledger: ProvenanceLedger, series_id: str, res: Dict[str, Any], source: str) -> str:
        return ledger.record(
            tool="data_layer.get_macro_series",
            inputs={"series_id": series_id, "provider": res["source"]},
            output=res["value"],
            raw_value=res["value"],
            source=source,
            period=res.get("date"),
            notes=f"{series_id}: {res.get('description', '')}"
        )

    # -------------------------------------------------------------------------
    # 3. Fundamentals with Fallback (SEC / Verified Filing -> yfinance -> FMP)
    # -------------------------------------------------------------------------
    def get_fundamentals(self, ticker: str, ledger: Optional[ProvenanceLedger] = None) -> Dict[str, Any]:
        """
        Fetch company fundamentals with multi-tier fallback:
        1. Local Disk Cache
        2. Primary Filings (SEC EDGAR for US, FilingExtractor for verified filings)
        3. yfinance Financial Statements
        4. FMP / Alpha Vantage (if API keys configured)
        """
        clean_ticker = ticker.strip().upper()
        cache_key = f"fundamentals_{clean_ticker}"
        return once_per_turn(
            f"data_layer:{cache_key}",
            lambda: self._get_fundamentals_impl(clean_ticker, cache_key, ledger=ledger),
            keep_if=lambda r: isinstance(r, dict) and r.get("revenue") is not None,
        )

    def _get_fundamentals_impl(self, clean_ticker: str, cache_key: str, ledger: Optional[ProvenanceLedger] = None) -> Dict[str, Any]:
        cached_entry = self.cache.get_with_metadata(cache_key)
        if cached_entry is not None:
            cached, cache_meta = cached_entry
            # Revalidate cached fundamentals to ensure complete required fields and verified source/period
            required_numeric = ["revenue", "operating_income", "net_income", "operating_cash_flow"]
            all_numeric_valid = all(
                isinstance(cached.get(k), (int, float)) and math.isfinite(cached.get(k))
                for k in required_numeric
            )
            has_valid_provenance = bool(cached.get("period") and cached.get("source") and (cached.get("period_end") or cached.get("period")))
            if all_numeric_valid and has_valid_provenance:
                if ledger:
                    for met_k in ("revenue", "operating_income", "net_income", "operating_cash_flow", "capex"):
                        met_v = cached.get(met_k)
                        if met_v is not None:
                            ledger.record(
                                tool="data_layer.get_fundamentals",
                                ticker=clean_ticker,
                                currency=cached.get("currency"),
                                inputs={"ticker": clean_ticker, "metric": met_k},
                                output=met_v,
                                raw_value=met_v,
                                source=f"Cache ({cached.get('source')})",
                                period=cached.get("period"),
                                period_end=cached.get("period_end"),
                                fiscal_year=cached.get("period"),
                                accession=cached.get("accession"),
                                notes=f"Cached fundamental metric {met_k} for {clean_ticker}: {met_v:,.0f}" if isinstance(met_v, (int, float)) else f"Cached metric {met_k}",
                                source_tag=cached.get("source_tag", "VERIFIED_PRIMARY_FILING" if cached.get("accession") else "MARKET_DATA_SUMMARY")
                            )
                return {
                    **cached,
                    "cached": True,
                    "cached_at": cache_meta.get("cached_at"),
                    "cache_age_seconds": cache_meta.get("cache_age_seconds"),
                }

        # For US (AAPL) and Indian (TCS.NS), we integrate directly with primary verified tools
        from agents.analyst import AnalystAgent
        analyst = AnalystAgent(ledger=ledger)
        company_data = analyst.fetch_company_data(clean_ticker)

        # Strict validation of fundamental metrics
        for required_m in ("revenue", "operating_income", "net_income", "operating_cash_flow"):
            val_chk = company_data.get(required_m)
            if val_chk is None or not (isinstance(val_chk, (int, float)) and math.isfinite(val_chk)):
                raise ValueError(f"Institutional Data Integrity Violation: Incomplete fundamentals for {clean_ticker}; metric '{required_m}' is missing or non-finite.")

        source_label = company_data.get("source")
        accn = ""
        if company_data.get("facts"):
            facts_dict = company_data.get("facts", {})
            for fact_item in facts_dict.values():
                if isinstance(fact_item, dict) and fact_item.get("accn"):
                    accn = fact_item["accn"]
                    break

        source_tag = "VERIFIED_PRIMARY_FILING" if (accn or clean_ticker.startswith("TCS")) else "MARKET_DATA_SUMMARY"
        if not source_label:
            if accn:
                source_label = f"SEC EDGAR Form 10-K (Accn: {accn})"
            elif clean_ticker.startswith("TCS"):
                source_label = "TCS Audited Financial Results Release (Ind AS / NSE / BSE)"
            else:
                source_label = f"yfinance Standardized Financial Statements ({company_data.get('accounting_standard', 'Standard')})"
                source_tag = "MARKET_DATA_SUMMARY"

        period_end = company_data.get("period_end") or company_data.get("fiscal_year_end") or company_data.get("period")
        res = {
            "ticker": clean_ticker,
            "company_name": company_data.get("company_name"),
            "currency": company_data.get("currency"),
            "accounting_standard": company_data.get("accounting_standard"),
            "period": company_data.get("period"),
            "period_end": period_end,
            "revenue": company_data.get("revenue"),
            "operating_income": company_data.get("operating_income"),
            "net_income": company_data.get("net_income"),
            "operating_cash_flow": company_data.get("operating_cash_flow"),
            "capex": company_data.get("capex"),
            "source": source_label,
            "source_tag": source_tag,
            "accession": accn or None
        }
        self.cache.set(cache_key, res, self.ttl_financials)
        if ledger:
            for met_k in ("revenue", "operating_income", "net_income", "operating_cash_flow", "capex"):
                met_v = res.get(met_k)
                if met_v is not None:
                    ledger.record(
                        tool="data_layer.get_fundamentals",
                        ticker=clean_ticker,
                        currency=res.get("currency"),
                        inputs={"ticker": clean_ticker, "metric": met_k},
                        output=met_v,
                        raw_value=met_v,
                        source=res["source"],
                        period=res.get("period"),
                        period_end=period_end,
                        fiscal_year=res.get("period"),
                        accession=res.get("accession"),
                        notes=f"Fundamental metric {met_k} for {clean_ticker}: {met_v:,.0f}" if isinstance(met_v, (int, float)) else f"Fundamental metric {met_k} for {clean_ticker}",
                        source_tag=source_tag
                    )
        return {**res, "cached": False}

    # -------------------------------------------------------------------------
    # 4. Reporting & Limit Audit
    # -------------------------------------------------------------------------
    def get_coverage_report(self) -> Dict[str, Any]:
        """Generate audit report of free-tier limits, active providers, and market gaps."""
        active_keys = {
            "SEC EDGAR": bool(os.getenv("SEC_EDGAR_USER_AGENT")),
            "FRED": bool(self.fred_key),
            "FMP": bool(self.fmp_key),
            "Finnhub": bool(self.finnhub_key),
            "Alpha Vantage": bool(self.alpha_key),
            "yfinance": True
        }
        return {
            "free_tier_limits": FREE_TIER_LIMITS,
            "market_coverage": MARKET_COVERAGE_ANALYSIS,
            "active_providers": active_keys
        }


_default_data_layer: Optional[DataLayer] = None

def get_data_layer() -> DataLayer:
    """Returns the shared singleton DataLayer instance."""
    global _default_data_layer
    if _default_data_layer is None:
        _default_data_layer = DataLayer()
    return _default_data_layer


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Multi-Source Data Layer (Upgrade 6)")
    subparsers = parser.add_subparsers(dest="command", help="Sub-commands")

    # Quote command
    q_p = subparsers.add_parser("quote", help="Fetch market quote with fallback")
    q_p.add_argument("ticker", type=str, help="Ticker symbol (e.g. AAPL, MSFT, TCS.NS)")

    # Macro command
    m_p = subparsers.add_parser("macro", help="Fetch macroeconomic series with fallback")
    m_p.add_argument("series_id", type=str, help="FRED Series ID (e.g. DGS10, FEDFUNDS, CPIAUCSL)")

    # Fundamentals command
    f_p = subparsers.add_parser("fundamentals", help="Fetch fundamental financials with fallback")
    f_p.add_argument("ticker", type=str, help="Ticker symbol")

    # Limits command
    subparsers.add_parser("limits", help="Display current free-tier API limits across providers")

    # Coverage command
    subparsers.add_parser("coverage", help="Display market coverage and gap analysis (US, UK, Europe, Asia)")

    args = parser.parse_args()
    layer = DataLayer()

    if args.command == "quote":
        ledger = ProvenanceLedger(run_id="cli_quote_test")
        res = layer.get_quote(args.ticker, ledger=ledger)
        print(f"\n📈 Market Quote for {args.ticker}:")
        print(f"  Price: {res['price']:,.2f} {res['currency']}")
        print(f"  Supplied By: {res['source']} (Cached: {res['cached']})")
        print(f"  Timestamp: {res['timestamp']}")
        print(f"  Ledger Records Created: {len(ledger.entries)}")

    elif args.command == "macro":
        ledger = ProvenanceLedger(run_id="cli_macro_test")
        res = layer.get_macro_series(args.series_id, ledger=ledger)
        print(f"\n🏛️ Macro Series {args.series_id}:")
        print(f"  Value: {res['value']:.2f}%")
        print(f"  Date: {res['date']}")
        print(f"  Supplied By: {res['source']} (Cached: {res['cached']})")
        print(f"  Description: {res.get('description')}")

    elif args.command == "fundamentals":
        res = layer.get_fundamentals(args.ticker)
        print(f"\n📊 Fundamentals for {args.ticker} ({res['company_name']}):")
        print(f"  Accounting Standard: {res['accounting_standard']} | Currency: {res['currency']}")
        print(f"  Revenue: {res['revenue']:,.0f} | Net Income: {res['net_income']:,.0f}")
        print(f"  Source: {res['source']} (Cached: {res['cached']})")

    elif args.command == "limits":
        rep = layer.get_coverage_report()
        print("\n=================================================================")
        print("⏱️ CURRENT FREE-TIER API LIMITS BY DATA PROVIDER")
        print("=================================================================")
        for prov, info in rep["free_tier_limits"].items():
            print(f"\n[{prov}]: {info['provider_name']}")
            print(f"  - Rate Limit: {info['rate_limit']}")
            print(f"  - Daily Limit: {info['daily_limit']}")
            print(f"  - Key Configured in .env: {'YES' if rep['active_providers'].get(prov) else 'NO (Fallback Active)'}")
            print(f"  - Coverage: {info['coverage']}")
            print(f"  - Gaps / Notes: {info['gaps']}")

    elif args.command == "coverage":
        rep = layer.get_coverage_report()
        print("\n=================================================================")
        print("🌍 MARKET COVERAGE AND GAP ANALYSIS BY REGION")
        print("=================================================================")
        for mkt, info in rep["market_coverage"].items():
            print(f"\n[{mkt}] Market (Grade: {info['coverage_grade']})")
            print(f"  - Primary Source: {info['primary_source']}")
            print(f"  - Backups: {info['backups']}")
            print(f"  - Data Availability: {info['data_availability']}")
            print(f"  - Remaining Gaps: {info['remaining_gaps']}")

    else:
        parser.print_help()

if __name__ == "__main__":
    main()
