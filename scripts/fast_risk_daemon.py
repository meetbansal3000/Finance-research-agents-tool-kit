"""
scripts/fast_risk_daemon.py
Standalone Decoupled Fast Risk Daemon for the Meridian Paper Portfolio.

Runs outside Streamlit so stop-losses, trailing profit locks, take-profits,
and approved cash deployments react in <1 second regardless of whether a
browser tab is open or your phone screen is locked.
"""

from __future__ import annotations

import argparse
import datetime
import logging
import os
import signal
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from tools.alpaca_stream import get_alpaca_stream
from tools.auto_portfolio_manager import (
    DEFAULT_DAEMON_STATUS_PATH,
    AutoPortfolioManager,
    get_auto_pilot_paths,
    save_fast_daemon_status,
)
from tools.broker_client import AlpacaBrokerClient, is_kill_switch_active
from tools.chart_strategy_engine import run_chart_strategy_cycle
from tools.desk_data_loader import DEFAULT_JOURNAL_DIR
from tools.drift_monitor import DriftMonitor
from tools.eod_report import DEFAULT_REPORTS_DIR, generate_eod_report
from tools.market_calendar import is_nse_trading_day, is_nyse_trading_day
from tools.paper_trading import FileLock, PaperTradingEngine
from tools.risk_budget import is_eod_entry_cutoff_active
from tools.telegram_bot import TelegramCommandBot

logger = logging.getLogger(__name__)

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(PROJECT_DIR, ".env"), override=False)
except Exception as exc:
    logger.debug("python-dotenv not loaded: %s", exc)

STOP_FLAG_PATH = os.path.join(PROJECT_DIR, "journal", "fast_daemon.stop")
PID_LOCK_PATH = os.path.join(PROJECT_DIR, "journal", "fast_daemon.pid.lock")
MAX_CONSECUTIVE_ERRORS = 5
_SLOW_SCAN_GUARD_LOCK = threading.Lock()
_SLOW_SCAN_LOCK = _SLOW_SCAN_GUARD_LOCK


def _execute_slow_scan_and_chart(
    mgr: AutoPortfolioManager,
    *,
    now_et_override: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Run periodic slow scan + chart strategy cycle cleanly for sync or background execution."""
    cfg = mgr.get_config()
    region = (getattr(mgr, "market_region", None) or getattr(cfg, "market_region", "US") or "US").strip().upper()
    desk_cfg = mgr.get_desk_v2_config() if hasattr(mgr, "get_desk_v2_config") else None
    cutoff_hhmm = "15:10" if region == "IN" else (desk_cfg.eod_entry_cutoff_et if desk_cfg is not None else "15:25")
    slow_kw: Dict[str, Any] = {
        "execute_trades": bool(cfg.enabled),
        "force_after_hours": bool(cfg.allow_after_hours_paper),
    }
    if now_et_override is not None:
        slow_kw["now_et_override"] = now_et_override
    res = mgr.run_slow_scan(**slow_kw)
    finished_ts = time.monotonic()
    killed, kill_reason = is_kill_switch_active()
    eod_blocked, eod_reason = is_eod_entry_cutoff_active(
        now_et=now_et_override,
        cutoff_hhmm=cutoff_hhmm,
        allow_after_hours=bool(cfg.allow_after_hours_paper),
        market_region=region,
    )
    if region == "IN":
        chart_cycle_res: Dict[str, Any] = {
            "ok": True,
            "status": "SKIPPED_NON_US_REGION",
            "results": [],
        }
    elif killed:
        chart_cycle_res = {
            "ok": False,
            "status": "BLOCKED_BY_KILL_SWITCH",
            "reason": kill_reason,
            "results": [],
        }
    elif eod_blocked:
        chart_cycle_res = {
            "ok": True,
            "status": "BLOCKED_EOD_CUTOFF",
            "reason": eod_reason,
            "results": [],
        }
    else:
        try:
            strict_cloud = os.getenv("STRICT_CLOUD", "false").strip().lower() in ("1", "true", "yes")
            chart_cycle_res = run_chart_strategy_cycle(
                paper_engine=mgr.engine,
                strict_cloud=strict_cloud,
                enable_vision=False,
                now_utc=now_et_override,
                allow_after_hours=bool(cfg.allow_after_hours_paper),
            )
        except Exception as exc:
            logger.warning("Chart strategy cycle failed: %s", exc)
            chart_cycle_res = {
                "ok": False,
                "status": "ERROR",
                "reason": str(exc),
                "results": [],
            }
    eod_res: Dict[str, Any] = {"ran": False, "reason": "PYTEST_SKIP"}
    if not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            eod_res = maybe_run_eod_reconciliation(mgr, now_et=now_et_override)
        except Exception as exc:
            logger.warning("EOD reconciliation trigger failed: %s", exc)
            eod_res = {"ran": False, "reason": f"ERROR: {exc}"}
    return {
        "result": res,
        "chart_cycle_res": chart_cycle_res,
        "eod_reconciliation": eod_res,
        "new_slow_ts": finished_ts,
    }


def maybe_run_eod_reconciliation(
    mgr: AutoPortfolioManager,
    *,
    now_et: Optional[datetime.datetime] = None,
    journal_dir: Optional[Path] = None,
    output_dir: Optional[Path] = None,
    broker: Optional[AlpacaBrokerClient] = None,
    skip_alpaca_api: bool = False,
) -> Dict[str, Any]:
    """Run idempotent post-close DriftMonitor + EOD audit once per trading day (>= 16:05 ET or >= 15:35 IST)."""
    region = (getattr(mgr, "market_region", None) or getattr(getattr(mgr, "engine", None), "market_region", "US") or "US").strip().upper()
    if region == "IN":
        ist_tz = ZoneInfo("Asia/Kolkata")
        eff_now = (now_et or datetime.datetime.now(ist_tz)).astimezone(ist_tz)
        if not is_nse_trading_day(eff_now.date()):
            return {"ran": False, "reason": "NON_TRADING_DAY"}
        if (eff_now.hour, eff_now.minute) < (15, 35):
            return {"ran": False, "reason": "BEFORE_EOD_WINDOW"}
        eff_skip_alpaca = True
    else:
        eff_now = (now_et or datetime.datetime.now(ZoneInfo("America/New_York"))).astimezone(ZoneInfo("America/New_York"))
        if not is_nyse_trading_day(eff_now.date()):
            return {"ran": False, "reason": "NON_TRADING_DAY"}
        if (eff_now.hour, eff_now.minute) < (16, 5):
            return {"ran": False, "reason": "BEFORE_EOD_WINDOW"}
        eff_skip_alpaca = bool(skip_alpaca_api)

    r_date = eff_now.date().isoformat()
    if output_dir is not None:
        eff_out = Path(output_dir)
    else:
        eff_out = (Path(DEFAULT_REPORTS_DIR) / "india") if region == "IN" else Path(DEFAULT_REPORTS_DIR)
    target_json = eff_out / f"eod_audit_{r_date}.json"
    if target_json.is_file():
        return {"ran": False, "reason": "ALREADY_GENERATED", "json_path": str(target_json)}

    pf_file = getattr(getattr(mgr, "engine", None), "portfolio_file", "")
    eff_j_dir = Path(journal_dir) if journal_dir else (Path(pf_file).resolve().parent if pf_file else Path(DEFAULT_JOURNAL_DIR))

    alp_acct: Optional[Dict[str, Any]] = None
    alp_pos: Optional[List[Dict[str, Any]]] = None
    alp_fills: List[Dict[str, Any]] = []
    if not eff_skip_alpaca:
        ap = broker or AlpacaBrokerClient(is_paper=True)
        if ap.is_configured:
            try:
                alp_acct = ap.get_account()
                alp_pos = ap.get_positions()
                alp_fills = ap.get_orders(status="closed", limit=200) or []
            except Exception as exc:
                logger.warning("Alpaca fetch skipped during daemon EOD recon: %s", exc)

    meridian_fills: List[Dict[str, Any]] = []
    if hasattr(mgr, "engine") and mgr.engine is not None:
        try:
            pf_state = mgr.engine.load_portfolio()
            for rec in list(pf_state.get("positions", [])) + list(pf_state.get("closed_trades", [])):
                opened = str(rec.get("opened_at") or rec.get("created_at") or rec.get("timestamp") or "")
                if opened[:10] == r_date or str(rec.get("closed_at") or "")[:10] == r_date:
                    meridian_fills.append(rec)
        except Exception as exc:
            logger.debug("Meridian fill harvest failed during EOD recon: %s", exc)

    drift_res = DriftMonitor(drift_dir=eff_j_dir / "drift_summaries").analyze_session_drift(
        meridian_fills=meridian_fills,
        alpaca_fills=alp_fills,
        session_date=r_date,
        persist=True,
    )
    report = generate_eod_report(
        report_date=r_date,
        journal_dir=eff_j_dir,
        output_dir=eff_out,
        alpaca_account=alp_acct,
        alpaca_positions=alp_pos,
        drift_summary=drift_res,
        skip_alpaca_api=eff_skip_alpaca,
        persist=True,
    )
    return {
        "ran": True,
        "report_date": r_date,
        "drift_paired_count": int(drift_res.get("paired_count", 0) or 0),
        "report": report,
    }


def run_daemon_iteration(
    mgr: AutoPortfolioManager,
    last_slow_ts: float,
    ticks_count: int,
    started_at: str,
    status_path: str = DEFAULT_DAEMON_STATUS_PATH,
    force_slow: bool = False,
    slow_scan_lock: Optional[threading.Lock] = None,
    now_et_override: Optional[datetime.datetime] = None,
    skip_slow: bool = False,
    last_chart_status: Optional[str] = None,
    last_chart_count: int = 0,
) -> Dict[str, Any]:
    """Execute one fast-tick (and periodic slow-scan) iteration and update heartbeat status."""
    cfg = mgr.get_config()
    now_mono = time.monotonic()
    slow_due = (not skip_slow) and (
        force_slow or (now_mono - last_slow_ts) >= max(15.0, float(cfg.slow_scan_seconds))
    )
    scan_lock = slow_scan_lock or _SLOW_SCAN_GUARD_LOCK

    if slow_due:
        if not scan_lock.acquire(blocking=False):
            logger.warning("Skipping overlapping slow scan: previous slow scan is still running.")
            pf_snap = mgr.engine.load_portfolio()
            res = {
                "timestamp_et": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "market_open": False,
                "execution_enabled": False,
                "latency_ms": 0.0,
                "total_equity": float(pf_snap.get("total_equity", 0.0) or 0.0),
                "cash_balance": float(pf_snap.get("cash_balance", 0.0) or 0.0),
                "unrealized_pnl": float(pf_snap.get("total_unrealized_pnl", 0.0) or 0.0),
                "realized_pnl": float(pf_snap.get("total_realized_pnl", 0.0) or 0.0),
                "open_positions": len(pf_snap.get("positions", [])),
                "actions_taken": [],
                "status": "SKIPPED_OVERLAP",
                "overlap_skipped": True,
            }
            new_slow_ts = last_slow_ts
            mode = "SKIPPED_OVERLAP"
            chart_cycle_res: Dict[str, Any] = {
                "ok": True,
                "status": "SKIPPED_OVERLAP",
                "results": [],
            }
        else:
            try:
                slow_out = _execute_slow_scan_and_chart(mgr, now_et_override=now_et_override)
                res = slow_out["result"]
                new_slow_ts = slow_out["new_slow_ts"]
                mode = "SLOW_SCAN"
                chart_cycle_res = slow_out["chart_cycle_res"]
            finally:
                scan_lock.release()
    else:
        fast_kw: Dict[str, Any] = {
            "execute_trades": bool(cfg.enabled),
            "force_after_hours": bool(cfg.allow_after_hours_paper),
        }
        if now_et_override is not None:
            fast_kw["now_et_override"] = now_et_override
        res = mgr.run_fast_tick(**fast_kw)
        new_slow_ts = last_slow_ts
        mode = "FAST_TICK"
        chart_cycle_res = {
            "ok": True,
            "status": last_chart_status or "SKIPPED_FAST_TICK",
            "results": [None] * max(0, int(last_chart_count or 0)),
        }

    ticks_count += 1
    region = (getattr(mgr, "market_region", None) or getattr(cfg, "market_region", "US") or "US").strip().upper()
    stream = get_alpaca_stream() if region == "US" else None
    if stream is not None:
        try:
            pf_syms = [
                str(p.get("symbol") or "").strip().upper()
                for p in mgr.engine.load_portfolio().get("positions", [])
                if p.get("asset_class") != "Options" and p.get("symbol")
            ]
            if stream.is_configured and pf_syms:
                stream.update_subscriptions(pf_syms)
        except Exception as exc:
            logger.warning("Failed to update Alpaca stream subscriptions: %s", exc)

    status = {
        "running": True,
        "market_region": region,
        "pid": os.getpid(),
        "started_at": started_at,
        "last_tick_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "timestamp_et": res.get("timestamp_et"),
        "mode": mode,
        "auto_pilot_enabled": bool(cfg.enabled),
        "market_open": bool(res.get("market_open", False)),
        "execution_enabled": bool(res.get("execution_enabled", False)),
        "alpaca_stream_connected": bool(stream.is_connected) if stream is not None else False,
        "fast_tick_seconds": int(cfg.fast_tick_seconds),
        "slow_scan_seconds": int(cfg.slow_scan_seconds),
        "last_latency_ms": float(res.get("latency_ms", 0.0) or 0.0),
        "ticks": ticks_count,
        "total_equity": float(res.get("total_equity", 0.0) or 0.0),
        "cash_balance": float(res.get("cash_balance", 0.0) or 0.0),
        "unrealized_pnl": float(res.get("unrealized_pnl", 0.0) or 0.0),
        "realized_pnl": float(res.get("realized_pnl", 0.0) or 0.0),
        "open_positions": int(res.get("open_positions", 0) or 0),
        "last_actions": list(res.get("actions_taken") or []),
        "chart_strategy_status": chart_cycle_res.get("status"),
        "chart_strategy_count": len(chart_cycle_res.get("results") or []),
    }
    try:
        save_fast_daemon_status(status, status_path=status_path)
    except (PermissionError, OSError) as exc:
        logger.warning("Failed to persist fast daemon status heartbeat %s: %s", status_path, exc)
    return {
        "status": status,
        "last_slow_ts": new_slow_ts,
        "ticks": ticks_count,
        "result": res,
    }


def _is_telegram_polling_enabled(cli_disabled: bool = False) -> bool:
    """Return True when inbound Telegram command polling should run in fast_risk_daemon."""
    if cli_disabled:
        return False
    raw = os.getenv("TELEGRAM_BOT_POLLING_ENABLED", "").strip().lower()
    if raw:
        return raw not in ("0", "false", "no", "off")
    # Avoid live Telegram network polling during unrelated pytest runs unless explicitly opted in.
    if os.getenv("PYTEST_CURRENT_TEST"):
        return False
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Meridian Fast Risk Daemon")
    parser.add_argument("--region", choices=["US", "IN"], default="US", help="Market region desk (US or IN)")
    parser.add_argument("--once", action="store_true", help="Run one slow+fast pass and exit")
    parser.add_argument("--tick-seconds", type=int, default=0, help="Override fast tick interval seconds")
    parser.add_argument("--no-telegram-bot", action="store_true", help="Disable inbound Telegram command polling")
    parser.add_argument(
        "--telegram-only",
        action="store_true",
        help="Run only the inbound Telegram command bot without executing trading ticks",
    )
    args = parser.parse_args()
    region = str(args.region or "US").strip().upper()
    reg_paths = get_auto_pilot_paths(region)
    status_path = reg_paths["daemon_status_path"]
    pid_lock_path = PID_LOCK_PATH if region == "US" else reg_paths["daemon_pid_lock_path"]
    stop_flag_path = STOP_FLAG_PATH if region == "US" else reg_paths["daemon_stop_flag_path"]

    singleton_lock: Optional[FileLock] = None
    if not args.once and not args.telegram_only and not os.getenv("PYTEST_CURRENT_TEST"):
        singleton_lock = FileLock(pid_lock_path, timeout=0.1)
        try:
            singleton_lock.acquire()
        except (TimeoutError, OSError):
            logger.warning("Another fast_risk_daemon instance (%s) already holds %s; exiting.", region, pid_lock_path)
            return

    # Clear stale stop flag on startup
    if os.path.isfile(stop_flag_path):
        try:
            os.remove(stop_flag_path)
        except Exception as exc:
            logger.warning("Failed to remove stale stop flag %s: %s", stop_flag_path, exc)

    pe = PaperTradingEngine(
        initial_capital=None,
        market_region=region,
        max_position_size_pct=0.20,
        enforce_journal_gate=True,
        real_brokerage_mode=True,
    )
    mgr = AutoPortfolioManager(engine=pe, market_region=region)
    stream = get_alpaca_stream() if region == "US" else None
    tg_bot: Optional[TelegramCommandBot] = None
    if args.telegram_only or (not args.once and _is_telegram_polling_enabled(args.no_telegram_bot)):
        tg_bot = TelegramCommandBot(engine=pe, mgr=mgr)
    started_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    last_slow_ts = 0.0
    ticks = 0
    consecutive_errors = 0
    stop_requested = False
    fatal_crash = False
    slow_executor = (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="meridian-slow-scan")
        if (not args.once and not args.telegram_only)
        else None
    )
    slow_future: Optional[Future] = None
    last_chart_status: Optional[str] = None
    last_chart_count = 0

    def _run_slow_bg() -> Dict[str, Any]:
        if not _SLOW_SCAN_GUARD_LOCK.acquire(blocking=False):
            return {"skipped": True, "new_slow_ts": last_slow_ts}
        try:
            return _execute_slow_scan_and_chart(mgr)
        finally:
            _SLOW_SCAN_GUARD_LOCK.release()

    def _handle_sig(_signum, _frame):
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    try:
        if tg_bot is not None:
            tg_bot.start()

        if args.telegram_only:
            while not stop_requested and not os.path.isfile(stop_flag_path):
                time.sleep(0.5)
            return

        if stream is not None and stream.is_configured and not args.once:
            init_syms = [
                str(p.get("symbol") or "").strip().upper()
                for p in pe.load_portfolio().get("positions", [])
                if p.get("asset_class") != "Options" and p.get("symbol")
            ]
            stream.start(init_syms or ["NVDA", "MU", "AAPL", "SPY"])

        while not stop_requested:
            killed, kill_reason = is_kill_switch_active()
            if killed:
                logger.critical("Fast risk daemon halting due to active kill switch: %s", kill_reason)
                break

            if os.path.isfile(stop_flag_path):
                try:
                    os.remove(stop_flag_path)
                except Exception as exc:
                    logger.warning("Failed to remove stop flag %s: %s", stop_flag_path, exc)
                break

            if slow_future is not None and slow_future.done():
                try:
                    slow_out = slow_future.result()
                    if not slow_out.get("skipped"):
                        last_slow_ts = float(slow_out.get("new_slow_ts") or time.monotonic())
                        cc_res = slow_out.get("chart_cycle_res") or {}
                        last_chart_status = cc_res.get("status")
                        last_chart_count = len(cc_res.get("results") or [])
                except Exception as exc:
                    logger.exception("Async slow scan worker failed: %s", exc)
                    from tools.alert_dispatcher import dispatch_system_issue_alert
                    dispatch_system_issue_alert(
                        alert_type="DAEMON_SLOW_SCAN_ERROR",
                        severity="WARNING",
                        message=f"Async slow scan failed: {type(exc).__name__}: {exc}",
                        symbol="DAEMON",
                    )
                finally:
                    slow_future = None

            cfg_now = mgr.get_config()
            slow_interval = max(15.0, float(cfg_now.slow_scan_seconds))
            if slow_executor is not None and slow_future is None:
                if ticks == 0 or (time.monotonic() - last_slow_ts) >= slow_interval:
                    slow_future = slow_executor.submit(_run_slow_bg)

            try:
                step = run_daemon_iteration(
                    mgr=mgr,
                    last_slow_ts=last_slow_ts,
                    ticks_count=ticks,
                    started_at=started_at,
                    status_path=status_path,
                    force_slow=bool(args.once),
                    skip_slow=bool(slow_executor is not None),
                    last_chart_status=last_chart_status,
                    last_chart_count=last_chart_count,
                )
                last_slow_ts = step["last_slow_ts"]
                ticks = step["ticks"]
                consecutive_errors = 0
            except Exception as exc:
                consecutive_errors += 1
                logger.exception(
                    "Fast risk daemon iteration failed (%d/%d): %s",
                    consecutive_errors,
                    MAX_CONSECUTIVE_ERRORS,
                    exc,
                )
                from tools.alert_dispatcher import dispatch_system_issue_alert
                is_fatal = consecutive_errors >= MAX_CONSECUTIVE_ERRORS
                dispatch_system_issue_alert(
                    alert_type="DAEMON_CIRCUIT_BREAKER_HALT" if is_fatal else "DAEMON_ITERATION_ERROR",
                    severity="CRITICAL" if is_fatal else "WARNING",
                    message=(
                        f"Fast risk daemon iteration failed ({consecutive_errors}/{MAX_CONSECUTIVE_ERRORS}): "
                        f"{type(exc).__name__}: {exc}. Portfolio file preserved untouched."
                    ),
                    symbol="DAEMON",
                    metrics={"consecutive_errors": consecutive_errors, "max_errors": MAX_CONSECUTIVE_ERRORS},
                )
                try:
                    from tools.antigravity_autofix import dispatch_issue_to_antigravity
                    import traceback
                    dispatch_issue_to_antigravity(
                        alert_type="DAEMON_CIRCUIT_BREAKER_HALT" if is_fatal else "DAEMON_ITERATION_ERROR",
                        step_name="fast_risk_daemon.run_daemon_iteration",
                        message=f"{type(exc).__name__}: {exc}",
                        symbol="DAEMON",
                        traceback_text=traceback.format_exc(),
                        metrics={"consecutive_errors": consecutive_errors},
                    )
                except Exception as agy_exc:
                    logger.warning("Antigravity escalation skipped: %s", agy_exc)
                if is_fatal:
                    logger.critical(
                        "Fast risk daemon circuit breaker tripped after %d consecutive errors; exiting.",
                        consecutive_errors,
                    )
                    fatal_crash = True
                    break
                if args.once:
                    break
                backoff_s = min(30.0, float(2 ** min(consecutive_errors - 1, 4)))
                time.sleep(backoff_s)
                continue

            if args.once:
                break

            cfg = mgr.get_config()
            sleep_s = max(1, int(args.tick_seconds or cfg.fast_tick_seconds or 2))
            for _ in range(sleep_s * 5):
                if stop_requested or os.path.isfile(stop_flag_path):
                    break
                time.sleep(0.2)
    finally:
        if slow_executor is not None:
            slow_executor.shutdown(wait=False, cancel_futures=True)
        if tg_bot is not None:
            try:
                tg_bot.stop()
            except Exception as exc:
                logger.warning("Failed to stop Telegram command bot cleanly: %s", exc)
        if stream is not None:
            try:
                stream.stop()
            except Exception as exc:
                logger.warning("Failed to stop Alpaca stream cleanly: %s", exc)
        if not args.telegram_only:
            try:
                save_fast_daemon_status(
                    {
                        "running": False,
                        "market_region": region,
                        "pid": None,
                        "started_at": started_at,
                        "stopped_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "ticks": ticks,
                    },
                    status_path=status_path,
                )
            except (PermissionError, OSError) as exc:
                logger.warning("Failed to save shutdown fast daemon status: %s", exc)
        if singleton_lock is not None:
            try:
                singleton_lock.release()
            except Exception as exc:
                logger.warning("Failed to release daemon singleton lock cleanly: %s", exc)
    if fatal_crash:
        sys.exit(1)


if __name__ == "__main__":
    main()
