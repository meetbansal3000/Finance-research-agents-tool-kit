"""
tests/test_codex_audit_controls.py
Regression & concurrency test suite closing the Codex audit report control gaps across:
1. tools/data_layer.py: Cross-process FileLock rate limiting & Alpha Vantage quota,
   cache age/timestamp metadata on cached quotes, and bounded ThreadPoolExecutor batching.
2. tools/calc/dcf.py: Strict non-empty/finite/non-bool validation, explicit converged/saturated
   solver status on reverse_dcf(), and currency-aware formatting without hardcoding '$'.
3. tools/ledger.py: Fail-closed HMAC strictness in production (including whitespace keys and
   override rejection) while preserving LEDGER_HMAC_STRICT=0 unit-test compatibility.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor

import pytest

from tools.calc.dcf import dcf, dcf_sensitivity_matrix, resolve_currency_symbol, reverse_dcf
from tools.data_layer import DataLayer, DiskCache, FileLock, TokenBucketRateLimiter
from tools.ledger import DEFAULT_HMAC_KEY, ProvenanceLedger, get_hmac_key

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


# ---------------------------------------------------------------------------
# 1. DataLayer Controls
# ---------------------------------------------------------------------------

def test_rate_limiter_cross_process_safety_and_no_timeout(tmp_path):
    """Concurrent subprocesses share rate_limiter_state.json via FileLock without races."""
    cache_dir = str(tmp_path / "rl_cache")
    script = (
        "import sys, time; "
        f"sys.path.insert(0, {REPO_ROOT!r}); "
        "from tools.data_layer import TokenBucketRateLimiter; "
        f"lim = TokenBucketRateLimiter(cache_dir={cache_dir!r}); "
        "lim.min_intervals['TEST_PROV'] = 0.08; "
        "lim.wait_if_needed('TEST_PROV'); "
        "print(f'{time.time():.6f}')"
    )

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(4)
    ]
    timestamps = []
    for p in procs:
        out, err = p.communicate(timeout=20)
        assert p.returncode == 0, f"Subprocess failed: {err}"
        timestamps.append(float(out.strip()))

    timestamps.sort()
    for earlier, later in zip(timestamps, timestamps[1:]):
        assert (later - earlier) >= 0.06, f"Rate limit violated across processes: {timestamps}"

    state_file = tmp_path / "rl_cache" / "rate_limiter_state.json"
    assert state_file.is_file()
    parsed = json.loads(state_file.read_text(encoding="utf-8"))
    assert "TEST_PROV" in parsed


def test_alpha_vantage_quota_cross_process_cap(tmp_path):
    """Concurrent subprocesses cannot exceed the 25/day Alpha Vantage quota cap."""
    import datetime

    cache_dir = tmp_path / "av_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    quota_file = cache_dir / "alpha_vantage_daily_quota.json"
    quota_file.write_text(
        json.dumps({"date": datetime.date.today().isoformat(), "calls": 15}),
        encoding="utf-8",
    )

    script = (
        "import json, sys; "
        f"sys.path.insert(0, {REPO_ROOT!r}); "
        "from tools.data_layer import TokenBucketRateLimiter; "
        f"lim = TokenBucketRateLimiter(cache_dir={str(cache_dir)!r}); "
        "res = [lim.check_alpha_vantage_quota() for _ in range(4)]; "
        "print(json.dumps(res))"
    )

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(4)
    ]
    all_results = []
    for p in procs:
        out, err = p.communicate(timeout=20)
        assert p.returncode == 0, f"Subprocess failed: {err}"
        all_results.extend(json.loads(out.strip()))

    allowed_count = sum(1 for allowed, _ in all_results if allowed)
    denied_count = sum(1 for allowed, _ in all_results if not allowed)
    assert allowed_count == 10
    assert denied_count == 6

    quota_data = json.loads(quota_file.read_text(encoding="utf-8"))
    assert quota_data["calls"] == 25


def test_file_lock_recovers_orphaned_empty_lock(tmp_path):
    """An empty/corrupt lock file older than stale_timeout is safely cleared."""
    lock_path = tmp_path / "orphan.lock"
    lock_path.write_text("", encoding="utf-8")
    old_ts = time.time() - 10.0
    os.utime(lock_path, (old_ts, old_ts))

    with FileLock(str(lock_path), timeout=1.0, stale_timeout=1.0):
        assert lock_path.exists()
    assert not lock_path.exists()


def test_cached_quote_exposes_age_and_timestamp(tmp_path, monkeypatch):
    """get_quote() and get_quotes_batch() expose cached_at & cache_age_seconds on cache hits."""
    dl = DataLayer()
    dl.cache = DiskCache(cache_dir=str(tmp_path / "quote_cache"))
    dl.limiter = TokenBucketRateLimiter(cache_dir=dl.cache.cache_dir)
    dl.limiter.min_intervals["yfinance"] = 0.0

    def mock_yf(ticker: str):
        return {
            "ticker": ticker,
            "price": 123.45,
            "currency": "USD",
            "shares_outstanding": 1000.0,
            "market_cap": 123450.0,
            "source": "yfinance",
            "timestamp": "2026-10-07T10:00:00",
        }

    monkeypatch.setattr(dl, "_fetch_yfinance_quote", mock_yf)

    live = dl.get_quote("AAPL")
    assert live["cached"] is False
    assert live["cached_at"] == "2026-10-07T10:00:00"
    assert live["cache_age_seconds"] == 0.0

    time.sleep(0.05)
    cached_single = dl.get_quote("AAPL")
    assert cached_single["cached"] is True
    assert cached_single["cached_at"] is not None
    assert cached_single["cache_age_seconds"] >= 0.04
    assert cached_single["timestamp"] == "2026-10-07T10:00:00"

    batch = dl.get_quotes_batch(["AAPL"])
    assert batch["AAPL"]["cached"] is True
    assert batch["AAPL"]["cached_at"] == cached_single["cached_at"]
    assert batch["AAPL"]["cache_age_seconds"] >= 0.04


def test_get_quotes_batch_bounded_parallel_and_deterministic(tmp_path, monkeypatch):
    """get_quotes_batch uses bounded concurrency while preserving deterministic order & ledger IDs."""
    dl = DataLayer()
    dl.cache = DiskCache(cache_dir=str(tmp_path / "batch_cache"))
    dl.limiter = TokenBucketRateLimiter(cache_dir=dl.cache.cache_dir)
    dl.limiter.min_intervals["yfinance"] = 0.0

    active_threads = 0
    peak_threads = 0
    counter_lock = threading.Lock()
    delays = {"AAPL": 0.08, "MSFT": 0.02, "NVDA": 0.05, "GOOGL": 0.01}

    def mock_yf(ticker: str):
        nonlocal active_threads, peak_threads
        with counter_lock:
            active_threads += 1
            peak_threads = max(peak_threads, active_threads)
        try:
            time.sleep(delays.get(ticker, 0.01))
            if ticker == "BAD":
                raise RuntimeError("Simulated ticker failure")
            return {
                "ticker": ticker,
                "price": 100.0 + len(ticker),
                "currency": "USD",
                "shares_outstanding": 1000.0,
                "market_cap": 100000.0,
                "source": "yfinance",
                "timestamp": "2026-10-07T12:00:00",
            }
        finally:
            with counter_lock:
                active_threads -= 1

    monkeypatch.setattr(dl, "_fetch_yfinance_quote", mock_yf)
    monkeypatch.setattr(dl, "finnhub_key", None)
    monkeypatch.setattr(dl, "massive_key", None)
    monkeypatch.setattr(dl, "fmp_key", None)
    monkeypatch.setattr(dl, "alpha_key", None)

    ledger = ProvenanceLedger(run_id="batch_det_run")
    res = dl.get_quotes_batch(["aapl", "MSFT", "BAD", "NVDA", "AAPL", "GOOGL"], ledger=ledger, max_workers=2)

    assert list(res.keys()) == ["AAPL", "MSFT", "BAD", "NVDA", "GOOGL"]
    assert peak_threads <= 2
    assert res["BAD"]["price"] is None and "error" in res["BAD"]
    assert res["AAPL"]["ledger_id"] == "LEDGER_0001"
    assert res["MSFT"]["ledger_id"] == "LEDGER_0002"
    assert res["NVDA"]["ledger_id"] == "LEDGER_0003"
    assert res["GOOGL"]["ledger_id"] == "LEDGER_0004"
    assert len(ledger.entries) == 4


# ---------------------------------------------------------------------------
# 2. DCF Controls
# ---------------------------------------------------------------------------

def test_dcf_validation_rejects_empty_nonfinite_and_booleans():
    with pytest.raises(ValueError, match="cannot be empty"):
        dcf(base_fcf=100.0, growth_rates=[], discount_rate=0.10, terminal_growth_rate=0.02, shares_outstanding=10.0)

    with pytest.raises(ValueError, match="cannot be empty"):
        dcf(base_fcf=100.0, growth_rates=None, discount_rate=0.10, terminal_growth_rate=0.02, shares_outstanding=10.0)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="finite numerical value"):
        dcf(base_fcf=True, growth_rates=[0.05], discount_rate=0.10, terminal_growth_rate=0.02, shares_outstanding=10.0)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="must be finite"):
        dcf(base_fcf=100.0, growth_rates=[0.05, float("nan")], discount_rate=0.10, terminal_growth_rate=0.02, shares_outstanding=10.0)

    with pytest.raises(ValueError, match="must be finite"):
        dcf(base_fcf=100.0, growth_rates=[True], discount_rate=0.10, terminal_growth_rate=0.02, shares_outstanding=10.0)  # type: ignore[list-item]


def test_reverse_dcf_explicit_converged_and_saturated_statuses():
    # Converged case
    conv = reverse_dcf(
        current_price=150.0,
        base_fcf=10.0,
        shares_outstanding=1.0,
        discount_rate=0.10,
        terminal_growth_rate=0.025,
        projection_years=5,
    )
    assert conv["result"]["solver_status"] == "CONVERGED"
    assert conv["result"]["converged"] is True
    assert conv["result"]["saturated"] is False
    assert conv["result"]["warnings"] == []

    # Upper-bound saturated case (>500% annual growth required)
    sat_max = reverse_dcf(
        current_price=1_000_000.0,
        base_fcf=1.0,
        shares_outstanding=1.0,
        discount_rate=0.10,
        terminal_growth_rate=0.025,
        projection_years=5,
    )
    assert sat_max["result"]["solver_status"] == "BOUND_SATURATED_MAX"
    assert sat_max["result"]["converged"] is False
    assert sat_max["result"]["saturated"] is True
    assert len(sat_max["result"]["warnings"]) == 1

    # Lower-bound saturated case (price far below -90% FCF decay value)
    sat_min = reverse_dcf(
        current_price=0.0001,
        base_fcf=100.0,
        shares_outstanding=1.0,
        discount_rate=0.10,
        terminal_growth_rate=0.025,
        projection_years=5,
    )
    assert sat_min["result"]["solver_status"] == "BOUND_SATURATED_MIN"
    assert sat_min["result"]["converged"] is False
    assert sat_min["result"]["saturated"] is True

    # Non-positive base FCF does not falsely report convergence or bound saturation
    non_pos = reverse_dcf(
        current_price=50.0,
        base_fcf=-10.0,
        shares_outstanding=1.0,
        discount_rate=0.10,
        terminal_growth_rate=0.025,
        projection_years=5,
    )
    assert non_pos["result"]["solver_status"] == "NON_POSITIVE_BASE_FCF"
    assert non_pos["result"]["converged"] is False
    assert non_pos["result"]["saturated"] is False
    assert non_pos["result"]["warnings"]


def test_dcf_currency_aware_formatting():
    assert resolve_currency_symbol("USD") == "$"
    assert resolve_currency_symbol("eur") == "€"
    assert resolve_currency_symbol("INR") == "₹"
    assert resolve_currency_symbol("GBP") == "£"
    assert resolve_currency_symbol("JPY") == "¥"
    assert resolve_currency_symbol("SEK") == "SEK "

    res_eur = dcf(
        base_fcf=100.0,
        growth_rates=[0.05] * 5,
        discount_rate=0.09,
        terminal_growth_rate=0.02,
        shares_outstanding=10.0,
        currency="EUR",
    )
    assert res_eur["result"]["currency"] == "EUR"
    assert res_eur["result"]["currency_symbol"] == "€"
    assert "$" not in res_eur["formatted"]
    assert "€" in res_eur["formatted"]
    assert "(EUR)" in res_eur["formatted"]

    rev_inr = reverse_dcf(
        current_price=1500.0,
        base_fcf=100.0,
        shares_outstanding=1.0,
        discount_rate=0.10,
        terminal_growth_rate=0.03,
        currency="INR",
    )
    assert rev_inr["result"]["currency_symbol"] == "₹"
    assert "$" not in rev_inr["formatted"]
    assert "₹1500.00/share INR" in rev_inr["formatted"]

    mat_gbp = dcf_sensitivity_matrix(
        base_fcf=100.0,
        growth_rates=[0.05] * 5,
        discount_rates=[0.09, 0.10],
        terminal_growth_rates=[0.02, 0.03],
        shares_outstanding=10.0,
        currency="GBP",
    )
    assert mat_gbp["currency"] == "GBP"
    assert mat_gbp["currency_symbol"] == "£"


# ---------------------------------------------------------------------------
# 3. Ledger HMAC Controls
# ---------------------------------------------------------------------------

def test_ledger_production_fails_closed_even_with_strict_zero_or_blank_key(tmp_path, monkeypatch):
    import tools.ledger as ledger_mod

    key_path = tmp_path / ".provenance_key.sec"
    monkeypatch.setattr(ledger_mod, "KEY_FILE_PATH", str(key_path))
    monkeypatch.delenv("LEDGER_HMAC_KEY", raising=False)

    for env_var in ("ENV", "APP_ENV", "ENVIRONMENT", "MERIDIAN_ENV"):
        monkeypatch.setenv(env_var, "production")
        monkeypatch.setenv("LEDGER_HMAC_STRICT", "0")
        with pytest.raises(ValueError, match="LEDGER_HMAC_KEY"):
            get_hmac_key()
        monkeypatch.setenv("LEDGER_HMAC_KEY", "   ")
        with pytest.raises(ValueError, match="LEDGER_HMAC_KEY"):
            get_hmac_key()
        monkeypatch.delenv("LEDGER_HMAC_KEY", raising=False)
        monkeypatch.delenv(env_var, raising=False)

    assert not key_path.exists()


def test_ledger_strict_and_compat_modes(monkeypatch):
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("MERIDIAN_ENV", raising=False)
    monkeypatch.delenv("LEDGER_HMAC_KEY", raising=False)

    # Whitespace-only key cannot satisfy strict mode
    monkeypatch.setenv("LEDGER_HMAC_STRICT", "1")
    monkeypatch.setenv("LEDGER_HMAC_KEY", "   ")
    with pytest.raises(ValueError, match="strict mode"):
        get_hmac_key()

    # Invalid LEDGER_HMAC_STRICT value fails closed
    monkeypatch.delenv("LEDGER_HMAC_KEY", raising=False)
    monkeypatch.setenv("LEDGER_HMAC_STRICT", "false")
    with pytest.raises(ValueError, match="Invalid LEDGER_HMAC_STRICT"):
        get_hmac_key()

    # Explicit LEDGER_HMAC_STRICT=0 compatibility mode emits warning & uses fallback
    monkeypatch.setenv("LEDGER_HMAC_STRICT", "0")
    with warnings.catch_warnings(record=True) as rec:
        warnings.simplefilter("always")
        assert get_hmac_key() == DEFAULT_HMAC_KEY
    assert any(issubclass(w.category, RuntimeWarning) for w in rec)


def test_ledger_thread_safe_recording_and_atomic_sidecar(tmp_path, monkeypatch):
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("LEDGER_HMAC_KEY", "prod-super-secret-hmac-key-32bytes!!")

    ledger = ProvenanceLedger(run_id="thread_test")

    def worker(idx: int) -> str:
        return ledger.record(
            tool="data_layer.get_quote",
            ticker=f"T{idx}",
            currency="USD",
            inputs={"idx": idx},
            output=100.0 + idx,
            raw_value=100.0 + idx,
            source="yfinance",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(worker, range(24)))

    assert len(set(ids)) == 24
    assert all(ledger.verify_entry_integrity(lid) for lid in ids)

    sidecar = ledger.save_sidecar(str(tmp_path / "audit_report.md"))
    loaded = ProvenanceLedger.load_sidecar(str(tmp_path / "audit_report.md"))
    assert len(loaded.entries) == 24
    assert all(loaded.verify_entry_integrity(lid) for lid in ids)
    assert os.path.isfile(sidecar)


def test_data_layer_massive_prev_close_fallback(tmp_path, monkeypatch):
    """DataLayer.get_quote falls back to Massive prev-close when primary sources fail."""
    dl = DataLayer()
    dl.cache = DiskCache(cache_dir=str(tmp_path / "massive_dl_cache"))
    dl.limiter = TokenBucketRateLimiter(cache_dir=dl.cache.cache_dir)
    dl.limiter.min_intervals["Massive"] = 0.0
    dl.finnhub_key = None
    dl.fmp_key = None
    dl.alpha_key = None
    dl.massive_key = "test-massive-key"

    monkeypatch.setattr(dl, "_fetch_yfinance_quote", lambda sym: (_ for _ in ()).throw(RuntimeError("yf down")))
    monkeypatch.setattr(
        dl,
        "_fetch_massive_quote",
        lambda sym: {
            "ticker": sym,
            "price": 343.76,
            "currency": "USD",
            "shares_outstanding": None,
            "market_cap": None,
            "source": "Massive",
            "timestamp": "2026-12-29T20:00:00",
        },
    )

    ledger = ProvenanceLedger(run_id="massive_fallback")
    q = dl.get_quote("AAPL", ledger=ledger)
    assert q["price"] == 343.76
    assert q["source"] == "Massive"
    assert q["ledger_id"] is not None
    assert dl._ledger_source_label("Massive") == "Massive Consolidated Prev Close API"
