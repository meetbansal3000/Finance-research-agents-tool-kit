"""
tools/desk_data_loader.py - Unified Read-Safe Data Loader for Desk V2 & Streamlit UI.

Loads portfolio, closed/open trades, trade ledger records, Auto-Pilot/daemon telemetry,
Alpaca-Meridian drift summaries, blocked-trade audits, shadow-mode logs, and promotion
scorecard state from configured persistence (`data.storage.get_storage()` or `journal/`).

Crucially, every read function is strictly non-mutating and returns clean empty-state
fallbacks when `journal/` or local runtime files do not exist (e.g., fresh GitHub
clones or Streamlit Cloud deployments).
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from data.storage import StorageBackend, get_storage
from tools.paper_trading import DEFAULT_CURRENCY, DEFAULT_STARTING_CAPITAL, get_currency_symbol

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_JOURNAL_DIR = PROJECT_ROOT / "journal"
DEFAULT_RUNTIME_SCHEMA_PATH = DEFAULT_JOURNAL_DIR / "schemas" / "desk_v2_runtime.schema.json"
_SCHEMA_CACHE: Dict[str, Dict[str, Any]] = {}


def _validate_node(data: Any, spec: Dict[str, Any], path: str, errors: List[str]) -> None:
    expected_t = spec.get("type")
    if expected_t is not None:
        t_list = expected_t if isinstance(expected_t, list) else [expected_t]
        py_ok = False
        for t_name in t_list:
            if t_name == "object" and isinstance(data, dict):
                py_ok = True
            elif t_name == "array" and isinstance(data, list):
                py_ok = True
            elif t_name == "string" and isinstance(data, str):
                py_ok = True
            elif t_name == "number" and isinstance(data, (int, float)) and not isinstance(data, bool):
                py_ok = True
            elif t_name == "integer" and isinstance(data, int) and not isinstance(data, bool):
                py_ok = True
            elif t_name == "null" and data is None:
                py_ok = True
        if not py_ok:
            errors.append(f"{path}: expected type {expected_t}, got {type(data).__name__}")
            return
    if "enum" in spec and data not in spec["enum"]:
        errors.append(f"{path}: value {data!r} not in {spec['enum']}")
    if isinstance(data, dict):
        for req_k in spec.get("required", []):
            if req_k not in data:
                errors.append(f"{path}.{req_k}: missing required key")
        for prop_k, prop_spec in (spec.get("properties") or {}).items():
            if prop_k in data:
                _validate_node(data[prop_k], prop_spec, f"{path}.{prop_k}", errors)
    elif isinstance(data, list) and "items" in spec:
        for idx, elem in enumerate(data[:50]):
            _validate_node(elem, spec["items"], f"{path}[{idx}]", errors)


def validate_runtime_payload(
    section: str,
    payload: Any,
    *,
    schema_path: Optional[Path] = None,
    strict: bool = False,
) -> Tuple[bool, List[str]]:
    """Validate a runtime JSON section against `desk_v2_runtime.schema.json` (advisory by default)."""
    s_path = Path(schema_path) if schema_path is not None else DEFAULT_RUNTIME_SCHEMA_PATH
    cache_key = str(s_path)
    schema = _SCHEMA_CACHE.get(cache_key)
    if schema is None:
        loaded = _safe_read_json(s_path)
        if not isinstance(loaded, dict):
            return True, []
        schema = loaded
        _SCHEMA_CACHE[cache_key] = schema

    section_spec = (schema.get("properties") or {}).get(section)
    if not isinstance(section_spec, dict):
        return True, []

    errors: List[str] = []
    _validate_node(payload, section_spec, section, errors)
    if errors:
        msg = f"Schema advisory warning for {section}: " + "; ".join(errors[:5])
        if strict:
            raise ValueError(msg)
        logger.warning(msg)
        return False, errors
    return True, []


def _empty_portfolio_state() -> Dict[str, Any]:
    init_cash = float(DEFAULT_STARTING_CAPITAL)
    curr = str(DEFAULT_CURRENCY or "USD").upper()
    return {
        "initial_cash": init_cash,
        "cash_balance": init_cash,
        "currency": curr,
        "currency_symbol": get_currency_symbol(curr),
        "created_at": "",
        "last_updated": "",
        "positions": [],
        "open_orders": [],
        "closed_trades": [],
        "brokerage_events": [],
        "total_invested": 0.0,
        "total_realized_pnl": 0.0,
        "total_unrealized_pnl": 0.0,
        "total_open_value": 0.0,
        "total_equity": init_cash,
        "net_return_dollar": 0.0,
        "portfolio_return_pct": 0.0,
        "reserved_cash": 0.0,
        "buying_power": init_cash,
        "open_orders_count": 0,
        "total_tca_paid_usd": 0.0,
        "total_borrow_fees_usd": 0.0,
        "total_dividends_net_usd": 0.0,
        "gross_exposure": 0.0,
        "net_exposure": 0.0,
        "leverage_ratio": 0.0,
        "max_leverage": 1.0,
        "margin_used": 0.0,
        "_data_source": "empty_fallback",
    }


def _safe_read_json(path: Path) -> Optional[Any]:
    raw_p = str(path)
    if "\x00" in raw_p:
        return None
    norm_p = os.path.normpath(os.path.abspath(raw_p))
    base_dir = os.path.normpath(os.path.abspath(os.path.dirname(norm_p)))
    if not norm_p.startswith(base_dir + os.sep):
        return None
    if not os.path.isfile(norm_p):
        return None
    for attempt in range(4):
        try:
            with open(norm_p, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (PermissionError, OSError) as exc:
            if attempt < 3:
                time.sleep(0.02 * (attempt + 1))
                continue
            logger.warning("Failed to parse JSON at %s: %s", norm_p, exc)
            return None
        except Exception as exc:
            logger.warning("Failed to parse JSON at %s: %s", norm_p, exc)
            return None
    return None


def _safe_read_jsonl(path: Path, limit: int = 100) -> List[Dict[str, Any]]:
    raw_p = str(path)
    if "\x00" in raw_p or limit <= 0:
        return []
    norm_p = os.path.normpath(os.path.abspath(raw_p))
    base_dir = os.path.normpath(os.path.abspath(os.path.dirname(norm_p)))
    if not norm_p.startswith(base_dir + os.sep):
        return []
    if not os.path.isfile(norm_p):
        return []
    records: List[Dict[str, Any]] = []
    max_bytes = max(512 * 1024, int(limit) * 8192)
    for attempt in range(4):
        try:
            with open(norm_p, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                start = max(0, size - max_bytes)
                fh.seek(start)
                raw = fh.read().decode("utf-8", errors="ignore")
            if start > 0:
                nl = raw.find("\n")
                raw = raw[nl + 1:] if nl >= 0 else ""
            lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            for ln in lines[-int(limit):]:
                try:
                    parsed = json.loads(ln)
                    if isinstance(parsed, dict):
                        records.append(parsed)
                except Exception:
                    continue
            records.reverse()
            return records
        except (PermissionError, OSError) as exc:
            if attempt < 3:
                time.sleep(0.02 * (attempt + 1))
                continue
            logger.warning("Failed to read JSONL at %s: %s", norm_p, exc)
            return []
        except Exception as exc:
            logger.warning("Failed to read JSONL at %s: %s", norm_p, exc)
            return []
    return records


def load_portfolio_state(
    portfolio_file: Optional[Union[str, Path]] = None,
    *,
    journal_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """
    Read `paper_portfolio.json` safely without creating files on disk if absent.
    Normalizes missing keys against `_empty_portfolio_state()`.
    """
    base = _empty_portfolio_state()
    j_dir = Path(journal_dir) if journal_dir is not None else DEFAULT_JOURNAL_DIR
    target = Path(portfolio_file) if portfolio_file is not None else (j_dir / "paper_portfolio.json")

    raw = _safe_read_json(target)
    if not isinstance(raw, dict):
        return base

    validate_runtime_payload("paper_portfolio", raw, strict=False)
    merged = {**base, **raw, "_data_source": "local_journal"}
    for list_key in ("positions", "open_orders", "closed_trades", "brokerage_events"):
        if not isinstance(merged.get(list_key), list):
            merged[list_key] = []
    return merged


def load_trade_ledger_records(
    *,
    mode: Optional[str] = "paper",
    ticker: Optional[str] = None,
    limit: int = 200,
    storage: Optional[StorageBackend] = None,
) -> List[Dict[str, Any]]:
    """Fetch persisted trade records from Supabase/SQLite storage with safe empty fallback."""
    try:
        eng = storage or get_storage(strict_cloud=False)
        rows = eng.fetch_trades(mode=mode, ticker=ticker, limit=int(limit))
        return rows if isinstance(rows, list) else []
    except Exception as exc:
        logger.warning("Unable to load trade_ledger records (%s); returning empty list.", exc)
        return []


def load_auto_pilot_snapshot(
    *,
    journal_dir: Optional[Union[str, Path]] = None,
    state_path: Optional[Union[str, Path]] = None,
    daemon_status_path: Optional[Union[str, Path]] = None,
    log_path: Optional[Union[str, Path]] = None,
    log_limit: int = 25,
) -> Dict[str, Any]:
    """Load Auto-Pilot state, fast risk daemon heartbeat, and recent cycle logs safely."""
    j_dir = Path(journal_dir) if journal_dir is not None else DEFAULT_JOURNAL_DIR
    s_path = Path(state_path) if state_path is not None else (j_dir / "auto_pilot_state.json")
    d_path = Path(daemon_status_path) if daemon_status_path is not None else (j_dir / "fast_daemon_status.json")
    l_path = Path(log_path) if log_path is not None else (j_dir / "auto_pilot_log.jsonl")

    raw_state = _safe_read_json(s_path)
    state = raw_state if isinstance(raw_state, dict) else {}
    state.setdefault("high_water_marks", {})
    state.setdefault("mc_stats_cache", {})
    state.setdefault("last_cycle_ts", 0.0)
    state.setdefault("last_summary", None)

    raw_daemon = _safe_read_json(d_path)
    daemon_status = raw_daemon if isinstance(raw_daemon, dict) else {"running": False, "pid": None, "ticks": 0}

    recent_logs = _safe_read_jsonl(l_path, limit=log_limit)
    return {
        "state": state,
        "daemon_status": daemon_status,
        "recent_logs": recent_logs,
        "has_state_file": s_path.is_file(),
        "has_daemon_file": d_path.is_file(),
    }


def load_drift_summaries(
    *,
    journal_dir: Optional[Union[str, Path]] = None,
    drift_dir: Optional[Union[str, Path]] = None,
    limit: int = 30,
) -> List[Dict[str, Any]]:
    """Load daily Alpaca-vs-Meridian drift summaries from `journal/drift_summaries/`."""
    j_dir = Path(journal_dir) if journal_dir is not None else DEFAULT_JOURNAL_DIR
    d_dir = Path(drift_dir) if drift_dir is not None else (j_dir / "drift_summaries")

    summaries: List[Dict[str, Any]] = []
    d_base = os.path.normpath(os.path.abspath(str(d_dir)))
    if os.path.isdir(d_base):
        files = sorted(Path(d_base).glob("*.json"), reverse=True)[: max(1, int(limit))]
        for fp in files:
            norm_fp = os.path.normpath(os.path.abspath(str(fp)))
            if not norm_fp.startswith(d_base + os.sep):
                continue
            item = _safe_read_json(Path(norm_fp))
            if isinstance(item, dict):
                validate_runtime_payload("drift_summary", item, strict=False)
                summaries.append(item)

    if not summaries:
        single_path = j_dir / "drift_summary.json"
        single = _safe_read_json(single_path)
        if isinstance(single, dict):
            summaries.append(single)
        elif isinstance(single, list):
            summaries.extend([x for x in single if isinstance(x, dict)][: int(limit)])

    return summaries


def load_blocked_trades_log(
    *,
    journal_dir: Optional[Union[str, Path]] = None,
    log_path: Optional[Union[str, Path]] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """Load audited risk-blocked or scaled-down trade rejections."""
    j_dir = Path(journal_dir) if journal_dir is not None else DEFAULT_JOURNAL_DIR
    target = Path(log_path) if log_path is not None else (j_dir / "blocked_trades.jsonl")
    return _safe_read_jsonl(target, limit=limit)


def load_shadow_trades(
    *,
    journal_dir: Optional[Union[str, Path]] = None,
    log_path: Optional[Union[str, Path]] = None,
    limit: int = 200,
) -> List[Dict[str, Any]]:
    """Load hypothetical shadow-mode sleeve executions."""
    j_dir = Path(journal_dir) if journal_dir is not None else DEFAULT_JOURNAL_DIR
    target = Path(log_path) if log_path is not None else (j_dir / "shadow_trades.jsonl")
    return _safe_read_jsonl(target, limit=limit)


def load_promotion_scorecard(
    *,
    journal_dir: Optional[Union[str, Path]] = None,
    scorecard_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Load persisted 20-day paper soak scorecard or return clean uninitialized fallback."""
    j_dir = Path(journal_dir) if journal_dir is not None else DEFAULT_JOURNAL_DIR
    target = Path(scorecard_path) if scorecard_path is not None else (j_dir / "promotion_scorecard.json")
    raw = _safe_read_json(target)
    if isinstance(raw, dict):
        return raw
    return {
        "available": False,
        "status": "NOT_EVALUATED",
        "trading_days_completed": 0,
        "target_trading_days": 20,
        "all_gates_passed": False,
        "gates": [],
    }


def load_desk_v2_dashboard_bundle(
    *,
    journal_dir: Optional[Union[str, Path]] = None,
    storage: Optional[StorageBackend] = None,
) -> Dict[str, Any]:
    """
    Single read-safe entrypoint for Desk V2 Streamlit dashboard & EOD reporting.
    Works identically when `journal/` is populated or completely absent.
    """
    j_dir = Path(journal_dir) if journal_dir is not None else DEFAULT_JOURNAL_DIR
    portfolio = load_portfolio_state(journal_dir=j_dir)
    ledger_trades = load_trade_ledger_records(mode="paper", limit=200, storage=storage)
    auto_pilot = load_auto_pilot_snapshot(journal_dir=j_dir)
    drift_summaries = load_drift_summaries(journal_dir=j_dir)
    blocked_trades = load_blocked_trades_log(journal_dir=j_dir)
    shadow_trades = load_shadow_trades(journal_dir=j_dir)
    scorecard = load_promotion_scorecard(journal_dir=j_dir)

    backend_name = "Local SQLite"
    try:
        eng = storage or get_storage(strict_cloud=False)
        backend_name = getattr(eng, "backend_name", "Local SQLite")
    except Exception:
        pass

    has_runtime_data = (
        portfolio.get("_data_source") != "empty_fallback"
        or bool(ledger_trades)
        or bool(auto_pilot.get("has_state_file"))
        or bool(drift_summaries)
        or bool(shadow_trades)
    )

    return {
        "portfolio": portfolio,
        "ledger_trades": ledger_trades,
        "auto_pilot": auto_pilot,
        "drift_summaries": drift_summaries,
        "blocked_trades": blocked_trades,
        "shadow_trades": shadow_trades,
        "scorecard": scorecard,
        "storage_backend": backend_name,
        "has_runtime_data": has_runtime_data,
    }
