"""
Provenance Ledger System with Cryptographic Integrity Verification
Tracks every financial data extraction and calculation with an immutable ledger ID,
source URL, input parameters, timestamp, raw output, and SHA-256 integrity signature.
"""

import datetime
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import warnings
from typing import Dict, Any, List, Optional, Tuple

logger = logging.getLogger(__name__)

_HMAC_KEY_LOCK = threading.Lock()
_SESSION_HMAC_KEY: Optional[bytes] = None
KEY_FILE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".provenance_key.sec")
DEFAULT_HMAC_KEY = b"antigravity-finance-hmac-key-v1"

_PRODUCTION_ENV_NAMES = ("ENV", "APP_ENV", "ENVIRONMENT", "MERIDIAN_ENV")
_PRODUCTION_ENV_VALUES = ("production", "prod")


def _is_production_env() -> bool:
    for var in _PRODUCTION_ENV_NAMES:
        if os.getenv(var, "").strip().lower() in _PRODUCTION_ENV_VALUES:
            return True
    return False


def get_hmac_key() -> bytes:
    """Load HMAC signing key from environment or persistent workspace key file, enforcing cryptographic security."""
    global _SESSION_HMAC_KEY
    key_str = os.getenv("LEDGER_HMAC_KEY")
    if key_str is not None and key_str.strip():
        return key_str.encode("utf-8")

    if _is_production_env():
        raise ValueError("LEDGER_HMAC_KEY environment variable is required when ENV=production.")

    strict_raw = os.getenv("LEDGER_HMAC_STRICT", "").strip().lower()
    if strict_raw in ("1", "true", "yes"):
        raise ValueError("LEDGER_HMAC_KEY environment variable is required in strict mode.")

    # Explicit test/legacy override mode (never permitted in production)
    if strict_raw == "0":
        msg = (
            "LEDGER_HMAC_KEY is unset and LEDGER_HMAC_STRICT=0; using insecure fallback HMAC key "
            "for dev/test compatibility. Set LEDGER_HMAC_KEY in production."
        )
        logger.warning(msg)
        warnings.warn(msg, RuntimeWarning, stacklevel=2)
        return DEFAULT_HMAC_KEY

    if strict_raw:
        raise ValueError(
            f"Invalid LEDGER_HMAC_STRICT value {strict_raw!r}; set LEDGER_HMAC_KEY or use '1'/'0'."
        )

    # Persistent workspace key ensures cross-process verifier consistency in local dev/tests.
    # Guard creation with an exclusive lock file so concurrent processes never overwrite each other's key.
    with _HMAC_KEY_LOCK:
        abs_key_path = os.path.abspath(KEY_FILE_PATH)
        key_dir = os.path.dirname(abs_key_path)
        os.makedirs(key_dir, exist_ok=True)
        lock_file = f"{abs_key_path}.lock"
        lock_fd: Optional[int] = None
        deadline = time.monotonic() + 5.0
        while True:
            try:
                lock_fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                break
            except (FileExistsError, OSError):
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"Institutional Key Concurrency Violation: Timed out waiting for key lock '{lock_file}'."
                    )
                time.sleep(0.02)

        try:
            if os.path.exists(abs_key_path):
                try:
                    with open(abs_key_path, "rb") as f:
                        content = f.read()
                    if len(content) < 32:
                        raise ValueError(
                            f"Workspace HMAC key at '{KEY_FILE_PATH}' is undersized ({len(content)} bytes < 32 bytes required)."
                        )
                    _SESSION_HMAC_KEY = content
                    return content
                except Exception as e:
                    raise RuntimeError(
                        f"Institutional Key Security Violation: Existing key file at '{KEY_FILE_PATH}' is corrupted or unreadable: {e}. Cannot silently rotate signing key."
                    )

            if _SESSION_HMAC_KEY is None:
                new_key = secrets.token_bytes(32)
                temp_key_file = f"{abs_key_path}.tmp.{os.getpid()}.{threading.get_ident()}"
                try:
                    with open(temp_key_file, "wb") as f:
                        f.write(new_key)
                        f.flush()
                        os.fsync(f.fileno())
                    if os.name != "nt" and hasattr(os, "chmod"):
                        os.chmod(temp_key_file, 0o600)
                    last_err: Optional[Exception] = None
                    for attempt in range(8):
                        try:
                            os.replace(temp_key_file, abs_key_path)
                            last_err = None
                            break
                        except (PermissionError, OSError) as exc:
                            last_err = exc
                            time.sleep(min(0.15, 0.02 * (attempt + 1)))
                    if last_err is not None:
                        raise last_err
                    _SESSION_HMAC_KEY = new_key
                except Exception as e:
                    if os.path.exists(temp_key_file):
                        try:
                            os.remove(temp_key_file)
                        except OSError:
                            pass
                    raise RuntimeError(
                        f"Institutional Key Persistence Failure: Failed to securely write workspace HMAC key: {e}"
                    )
            return _SESSION_HMAC_KEY
        finally:
            if lock_fd is not None:
                try:
                    os.close(lock_fd)
                except OSError:
                    pass
                try:
                    if os.path.exists(lock_file):
                        os.remove(lock_file)
                except OSError:
                    pass

def compute_entry_hash(
    ledger_id: str,
    tool: str,
    inputs: Dict[str, Any],
    raw_value: Any,
    source: str,
    timestamp: str,
    currency: Optional[str] = None,
    unit: Optional[str] = None,
    period_end: Optional[str] = None,
    fiscal_year: Optional[str] = None,
    run_id: Optional[str] = None,
    accession: Optional[str] = None,
    url: Optional[str] = None,
    notes: Optional[str] = None,
    source_tag: Optional[str] = None,
    form: Optional[str] = None
) -> str:
    """Compute true HMAC-SHA256 signature of all ledger entry fields to detect tampering."""
    serialized_inputs = json.dumps(inputs, sort_keys=True)
    payload = f"{ledger_id}|{tool}|{serialized_inputs}|{raw_value}|{source}|{timestamp}|{currency or ''}|{unit or ''}|{period_end or ''}|{fiscal_year or ''}|{run_id or ''}|{accession or ''}|{url or ''}|{notes or ''}|{source_tag or ''}|{form or ''}"
    return hmac.new(get_hmac_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()

class ProvenanceLedger:
    def __init__(self, run_id: Optional[str] = None):
        self.run_id = run_id or datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        self.entries: Dict[str, Dict[str, Any]] = {}
        self._payloads: Dict[str, Any] = {}
        self._counter = 1
        self._lock = threading.RLock()

    def format_citation(self, ledger_id: str, run_scoped: bool = False) -> str:
        """Format a citation token, optionally scoped by the unique execution run ID."""
        if run_scoped:
            return f"[{self.run_id}:{ledger_id}]"
        return f"[{ledger_id}]"

    def record(
        self,
        tool: str,
        inputs: Dict[str, Any],
        output: Any,
        source: str,
        form: Optional[str] = None,
        period: Optional[str] = None,
        raw_value: Optional[Any] = None,
        notes: Optional[str] = None,
        ticker: Optional[str] = None,
        currency: Optional[str] = None,
        unit: Optional[str] = None,
        period_end: Optional[str] = None,
        fiscal_year: Optional[str] = None,
        source_tag: Optional[str] = None,
        accession: Optional[str] = None,
        url: Optional[str] = None,
        doc_path: Optional[str] = None,
        payload: Optional[Any] = None,
        input_refs: Optional[List[str]] = None,
        step: Optional[int] = None,
    ) -> str:
        """Record a data extraction or calculation in the provenance ledger.
        Generates a unique ledger ID and cryptographic integrity signature.
        """
        with self._lock:
            ledger_id = f"LEDGER_{self._counter:04d}"
            self._counter += 1

        val = raw_value if raw_value is not None else output
        ts = datetime.datetime.now().isoformat()

        resolved_ticker = ticker or inputs.get("ticker") or inputs.get("symbol")
        resolved_currency = currency or inputs.get("currency")
        if not resolved_currency:
            if resolved_ticker in ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA"):
                resolved_currency = "USD"
            elif resolved_ticker and (resolved_ticker.endswith(".NS") or resolved_ticker.endswith(".BO")):
                resolved_currency = "INR"
            elif resolved_ticker and resolved_ticker.endswith(".L"):
                resolved_currency = "GBP"
            elif resolved_ticker and resolved_ticker.endswith(".DE"):
                resolved_currency = "EUR"
            elif resolved_ticker and (resolved_ticker.endswith(".TO") or resolved_ticker.endswith(".V")):
                resolved_currency = "CAD"
            elif inputs.get("unit") in ("USD", "INR", "EUR", "GBP"):
                resolved_currency = inputs.get("unit")
        resolved_unit = unit or inputs.get("unit") or "base"

        resolved_period_end = period_end or inputs.get("period_end") or inputs.get("end_date") or inputs.get("end")
        resolved_fiscal_year = fiscal_year or inputs.get("fiscal_year") or inputs.get("fy")
        if not resolved_fiscal_year and period and ("FY" in str(period) or str(period).startswith("20")):
            resolved_fiscal_year = str(period)
        if not resolved_period_end and period and re.match(r'^\d{4}-\d{2}-\d{2}$', str(period)):
            resolved_period_end = str(period)

        resolved_accession = accession or inputs.get("accession") or inputs.get("accession_number")
        resolved_url = url or inputs.get("url") or (str(source) if str(source).startswith("http") else None)

        resolved_source_tag = source_tag
        if not resolved_source_tag:
            src_str = str(source).lower()
            if "sec" in src_str or "edgar" in src_str:
                resolved_source_tag = "SEC"
            elif "yfinance" in src_str or "yahoo" in src_str:
                resolved_source_tag = "yfinance"
            elif "finnhub" in src_str:
                resolved_source_tag = "Finnhub"
            elif "fmp" in src_str:
                resolved_source_tag = "FMP"
            elif "nvidia" in src_str or "nim" in src_str:
                resolved_source_tag = "NVIDIA_NIM_INFERENCE"
            elif "cache" in src_str:
                resolved_source_tag = "cache"
            elif "calc" in tool:
                resolved_source_tag = "calc"
            else:
                resolved_source_tag = "primary_filing"

        entry_hash = compute_entry_hash(
            ledger_id=ledger_id,
            tool=tool,
            inputs=inputs,
            raw_value=val,
            source=source,
            timestamp=ts,
            currency=resolved_currency,
            unit=resolved_unit,
            period_end=resolved_period_end,
            fiscal_year=resolved_fiscal_year,
            run_id=self.run_id,
            accession=resolved_accession,
            url=resolved_url,
            notes=notes,
            source_tag=resolved_source_tag,
            form=form
        )

        entry = {
            "ledger_id": ledger_id,
            "run_id": self.run_id,
            "tool": tool,
            "ticker": resolved_ticker,
            "currency": resolved_currency,
            "unit": resolved_unit,
            "period_end": resolved_period_end,
            "fiscal_year": resolved_fiscal_year,
            "accession": resolved_accession,
            "url": resolved_url,
            "doc_path": doc_path or inputs.get("doc_path"),
            "source_tag": resolved_source_tag,
            "inputs": inputs,
            "output": output,
            "raw_value": val,
            "source": source,
            "form": form,
            "period": period,
            "notes": notes,
            "timestamp": ts,
            "integrity_hash": entry_hash
        }
        if input_refs is not None:
            entry["input_refs"] = list(input_refs)
        if step is not None:
            entry["step"] = int(step)
        with self._lock:
            self.entries[ledger_id] = entry
            if payload is not None:
                self._payloads[ledger_id] = payload
        return ledger_id

    def store_payload(self, ledger_id: str, payload: Any) -> None:
        """Attach a structured in-memory payload to an existing ledger entry."""
        with self._lock:
            if ledger_id not in self.entries:
                raise KeyError(f"Unknown ledger ID '{ledger_id}'.")
            self._payloads[ledger_id] = payload

    def get_payload(self, ledger_id: str) -> Any:
        """Return structured payload if stored; otherwise fall back to entry raw_value."""
        with self._lock:
            if ledger_id in self._payloads:
                return self._payloads[ledger_id]
            entry = self.entries.get(ledger_id)
            if entry is None:
                return None
            return entry.get("raw_value")

    def get_payload_preview(self, ledger_id: str, max_chars: int = 240) -> str:
        """Return a compact preview string safe for prompt injection/elision stubs."""
        value = self.get_payload(ledger_id)
        if value is None:
            return f"[{ledger_id}: missing]"
        try:
            text = json.dumps(value, default=str)
        except Exception:
            text = str(value)
        if len(text) > max_chars:
            text = text[:max_chars] + "..."
        return f"[{ledger_id} preview: {text}]"

    def verify_entry_integrity(self, ledger_id: str) -> bool:
        """Verify that a ledger entry has not been modified after creation."""
        with self._lock:
            entry = self.entries.get(ledger_id)
            if not entry or not isinstance(entry.get("integrity_hash"), str):
                return False

            expected_hash = compute_entry_hash(
                ledger_id=entry["ledger_id"],
                tool=entry["tool"],
                inputs=entry["inputs"],
                raw_value=entry["raw_value"],
                source=entry["source"],
                timestamp=entry["timestamp"],
                currency=entry.get("currency"),
                unit=entry.get("unit"),
                period_end=entry.get("period_end"),
                fiscal_year=entry.get("fiscal_year"),
                run_id=entry.get("run_id"),
                accession=entry.get("accession"),
                url=entry.get("url"),
                notes=entry.get("notes"),
                source_tag=entry.get("source_tag"),
                form=entry.get("form")
            )
            if hmac.compare_digest(entry["integrity_hash"], expected_hash):
                return True

            strict = _is_production_env() or os.getenv("LEDGER_HMAC_STRICT", "1").strip().lower() in ("1", "true", "yes")
            if strict:
                return False

            # Backwards compatibility check only for legacy unmigrated entries
            legacy_payload = f"{entry['ledger_id']}|{entry['tool']}|{json.dumps(entry['inputs'], sort_keys=True)}|{entry['raw_value']}|{entry['source']}|{entry['timestamp']}|{entry.get('currency') or ''}|{entry.get('unit') or ''}|{entry.get('period_end') or ''}|{entry.get('fiscal_year') or ''}"
            legacy_hash = hmac.new(get_hmac_key(), legacy_payload.encode("utf-8"), hashlib.sha256).hexdigest()
            return hmac.compare_digest(entry["integrity_hash"], legacy_hash)

    def get(self, ledger_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self.entries.get(ledger_id)

    def get_entry(self, ledger_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self.entries.get(ledger_id)

    @staticmethod
    def _sanitize_sidecar_filename(filepath: str) -> str:
        raw_name = os.path.basename(filepath)
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "", raw_name)
        if not safe_name:
            raise ValueError(f"Invalid sidecar filename: {filepath!r}")
        return safe_name if safe_name.endswith(".provenance.json") else f"{os.path.splitext(safe_name)[0]}.provenance.json"

    def save_sidecar(self, filepath: str, base_dir: Optional[str] = None) -> str:
        """Save the provenance ledger as a sidecar JSON file next to a report."""
        base = os.path.realpath(base_dir or os.path.dirname(os.path.abspath(filepath)))
        sidecar_name = self._sanitize_sidecar_filename(filepath)
        sidecar_path = os.path.realpath(os.path.join(base, sidecar_name))
        if not (sidecar_path == base or sidecar_path.startswith(base + os.sep)):
            raise ValueError(f"Path traversal detected for sidecar path: {filepath!r}")
        with self._lock:
            payload = {
                "run_id": self.run_id,
                "saved_at": datetime.datetime.now().isoformat(),
                "total_records": len(self.entries),
                "entries": dict(self.entries),
            }
        os.makedirs(os.path.dirname(sidecar_path), exist_ok=True)
        temp_path = f"{sidecar_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, sidecar_path)
        except Exception:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            raise
        return sidecar_path

    @classmethod
    def load_sidecar(cls, filepath: str, base_dir: Optional[str] = None) -> "ProvenanceLedger":
        base = os.path.realpath(base_dir or os.path.dirname(os.path.abspath(filepath)))
        sidecar_name = cls._sanitize_sidecar_filename(filepath)
        sidecar_path = os.path.realpath(os.path.join(base, sidecar_name))
        if not (sidecar_path == base or sidecar_path.startswith(base + os.sep)):
            raise ValueError(f"Path traversal detected for sidecar path: {filepath!r}")
        if not os.path.isfile(sidecar_path):
            raise FileNotFoundError(f"Provenance sidecar not found at {sidecar_path}")

        with open(sidecar_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        instance = cls(run_id=data.get("run_id"))
        instance.entries = data.get("entries", {})
        if instance.entries:
            ids = [int(k.split("_")[-1]) for k in instance.entries.keys() if "_" in k and k.split("_")[-1].isdigit()]
            instance._counter = (max(ids) + 1) if ids else 1
        return instance


# -----------------------------------------------------------------------------
# Zero-Copy Ledger Reference Resolution (`{"ref": "LEDGER_0007", "path": "..."}`)
# -----------------------------------------------------------------------------

_LEDGER_REF_ID_RE = re.compile(r"^LEDGER_\d+$")
_PATH_TOKEN_RE = re.compile(r"(?:^|\.)([A-Za-z_][A-Za-z0-9_]*)|\[(-?\d+)\]|\[((?:-?\d+)?):((?:-?\d+)?)\]")
_FULL_PATH_RE = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_]*|\[-?\d+\]|\[(?:-?\d+)?:(?:-?\d+)?\])"
    r"(?:\.[A-Za-z_][A-Za-z0-9_]*|\[-?\d+\]|\[(?:-?\d+)?:(?:-?\d+)?\])*$"
)


def _is_ledger_ref_dict(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("ref"), str)
        and bool(_LEDGER_REF_ID_RE.match(value["ref"]))
    )


def _extract_path(root: Any, path: str, ledger_id: str) -> Tuple[Any, Optional[str]]:
    if not _FULL_PATH_RE.match(path):
        return None, (
            f"Malformed path {path!r} for {ledger_id}; use dot fields, [index], or [start:end] "
            f"slices (e.g. 'closes[-20:]' or 'periods[0].revenue')."
        )
    cur = root
    traversed = ""
    for match in _PATH_TOKEN_RE.finditer(path):
        field_name, index_str, slice_start, slice_end = match.groups()
        if field_name is not None:
            if not isinstance(cur, dict):
                return None, (
                    f"{ledger_id} path {path!r}: expected dict at {traversed or 'root'} to read "
                    f"field {field_name!r}, got {type(cur).__name__}."
                )
            if field_name not in cur:
                keys = sorted(str(k) for k in cur.keys())[:10]
                hint = f" Available keys: {keys}." if keys else " Mapping is empty."
                return None, f"{ledger_id} path {path!r}: missing key {field_name!r} at {traversed or 'root'}.{hint}"
            cur = cur[field_name]
            traversed = f"{traversed}.{field_name}" if traversed else field_name
        elif index_str is not None:
            idx = int(index_str)
            if not isinstance(cur, (list, tuple)):
                return None, (
                    f"{ledger_id} path {path!r}: expected list/tuple at {traversed or 'root'} "
                    f"for index [{idx}], got {type(cur).__name__}."
                )
            try:
                cur = cur[idx]
            except IndexError:
                return None, (
                    f"{ledger_id} path {path!r}: index [{idx}] out of range for length "
                    f"{len(cur)} at {traversed or 'root'}."
                )
            traversed = f"{traversed}[{idx}]"
        else:
            if not isinstance(cur, (list, tuple)):
                return None, (
                    f"{ledger_id} path {path!r}: expected list/tuple at {traversed or 'root'} "
                    f"for slice [{slice_start or ''}:{slice_end or ''}], got {type(cur).__name__}."
                )
            start = int(slice_start) if slice_start else None
            end = int(slice_end) if slice_end else None
            cur = cur[slice(start, end)]
            traversed = f"{traversed}[{slice_start or ''}:{slice_end or ''}]"
    return cur, None


def resolve_ledger_refs(
    args: Any,
    ledger: ProvenanceLedger,
    current_step: Optional[int] = None,
) -> Tuple[Any, List[str], List[str]]:
    """
    Recursively resolve zero-copy ledger references inside tool arguments.

    Supported forms:
      - `{"ref": "LEDGER_0007"}`
      - `{"ref": "LEDGER_0007", "path": "closes[-20:]"}`
      - `{"ref": "LEDGER_0007", "label": "NVDA"}`

    Rejects same-step forward references when `current_step` is supplied and collects
    actionable error hints instead of raising.

    Returns `(resolved_args, referenced_ids, errors)`.
    """
    referenced: List[str] = []
    seen_refs = set()
    errors: List[str] = []

    def _walk(value: Any) -> Any:
        if _is_ledger_ref_dict(value):
            ledger_id = value["ref"]
            allowed_keys = {"ref", "path", "label"}
            extra = [k for k in value.keys() if k not in allowed_keys]
            if extra:
                errors.append(
                    f"Invalid reference {ledger_id}: unexpected keys {sorted(extra)}. "
                    f"Use only {{'ref': '{ledger_id}', 'path': '...'}}."
                )
                return value
            if "path" in value and "label" in value:
                errors.append(
                    f"Invalid reference {ledger_id}: 'label' cannot be combined with 'path'."
                )
                return value
            if "path" in value and not isinstance(value["path"], str):
                errors.append(
                    f"Invalid reference {ledger_id}: 'path' must be a string (e.g. 'closes[-20:]')."
                )
                return value

            entry = ledger.get_entry(ledger_id)
            if entry is None:
                available = sorted(ledger.entries.keys())[-5:]
                hint = f" Recent entries: {available}." if available else " Ledger is empty."
                errors.append(f"Unknown ledger reference '{ledger_id}'.{hint}")
                return value

            if current_step is not None and entry.get("step") is not None and int(entry["step"]) == int(current_step):
                errors.append(
                    f"Same-step forward reference '{ledger_id}' rejected (entry step={entry['step']} == current_step={current_step}). "
                    f"Wait until the next step to reference this output."
                )
                return value

            if ledger_id not in seen_refs:
                seen_refs.add(ledger_id)
                referenced.append(ledger_id)

            payload = ledger.get_payload(ledger_id)
            path = value.get("path")
            if path is not None:
                if path == "":
                    return payload
                extracted, err = _extract_path(payload, path, ledger_id)
                if err is not None:
                    errors.append(err)
                    return value
                return extracted
            return payload

        if isinstance(value, list):
            return [_walk(item) for item in value]
        if isinstance(value, dict):
            return {k: _walk(v) for k, v in value.items()}
        return value

    resolved = _walk(args)
    return resolved, referenced, errors
