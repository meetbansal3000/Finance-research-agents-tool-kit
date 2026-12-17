"""
tools/antigravity_autofix.py
Non-blocking incident escalation & automated fix handoff to Antigravity.

When a portfolio/daemon bug or runtime error is excluded by the trading loop:
1. Appends the incident + traceback to `journal/antigravity_issue_queue.jsonl`.
2. Deduplicates/throttles dispatches per (alert_type, symbol, step_name) so a fast
   1-second loop never spawns duplicate Antigravity sessions.
3. Hands the issue to Antigravity via:
   - Local Antigravity `ConversationService/CreateConversation` (when running with
     `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` in environment), OR
   - Headless `agy -p ... --mode accept-edits` CLI fallback in a background thread.
4. Pings Telegram with the dispatch status (conversation ID, fix summary, or sign-in hint).
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_ISSUE_QUEUE_PATH = os.path.join(PROJECT_DIR, "journal", "antigravity_issue_queue.jsonl")
DEFAULT_FIX_LOGS_DIR = os.path.join(PROJECT_DIR, "journal", "antigravity_fixes")

_GUARD_LOCK = threading.Lock()
_LAST_DISPATCH_TIMES: Dict[Tuple[str, str, str], float] = {}
_ACTIVE_CLI_WORKERS = 0


def _resolve_agy_exe() -> Optional[str]:
    found = shutil.which("agy")
    if found:
        return found
    win_default = r"D:\AI-Workspace\Tools\agy\bin\agy.exe"
    return win_default if os.path.isfile(win_default) else None


def _build_fix_prompt(
    *,
    issue_id: str,
    alert_type: str,
    symbol: str,
    step_name: str,
    message: str,
    traceback_text: str,
) -> str:
    tb_excerpt = (traceback_text or "").strip()[-2500:]
    return (
        f"Automated Meridian Issue Report [{issue_id}]\n"
        f"- Alert Type: {alert_type}\n"
        f"- Symbol: {symbol}\n"
        f"- Step: {step_name}\n"
        f"- Message: {message}\n"
        f"- Workspace: {PROJECT_DIR}\n\n"
        "Hard Safety Rules:\n"
        "1. NEVER reset, delete, or overwrite `journal/paper_portfolio.json`.\n"
        "2. Inspect the failing code path and apply the smallest clean root-cause fix.\n"
        "3. Run targeted tests with `.\\.venv\\Scripts\\pytest.exe` and verify they pass.\n"
        "4. Report the root cause, files changed, and test results.\n\n"
        + (f"Traceback:\n```\n{tb_excerpt}\n```\n" if tb_excerpt else "")
    )


def _append_issue_record(queue_path: str, record: Dict[str, Any]) -> None:
    try:
        abs_q = os.path.normpath(os.path.abspath(queue_path))
        os.makedirs(os.path.dirname(abs_q), exist_ok=True)
        with open(abs_q, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, default=str) + "\n")
    except Exception as exc:
        logger.warning("Failed to append Antigravity issue queue record: %s", exc)


def _create_ls_conversation(
    *,
    title: str,
    prompt: str,
    tags: list[str],
    model: str = "pro",
) -> Tuple[bool, Dict[str, Any]]:
    ls_addr = os.getenv("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf_tok = os.getenv("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not ls_addr or not csrf_tok:
        return False, {"reason": "ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN not set"}

    body: Dict[str, Any] = {
        "title": title,
        "model": model,
        "tags": tags,
        "prompt": [{"text": prompt}],
    }
    proj_id = os.getenv("ANTIGRAVITY_PROJECT_ID", "").strip()
    if proj_id:
        body["projectId"] = proj_id

    url = f"http://{ls_addr}/product.v1.ConversationService/CreateConversation"
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf_tok,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            conv = payload.get("conversation") or {}
            return True, {"conversation_id": conv.get("id", ""), "status_code": resp.getcode()}
    except urllib.error.HTTPError as exc:
        return False, {"reason": f"HTTP {exc.code}: {exc}"}
    except Exception as exc:
        return False, {"reason": f"{type(exc).__name__}: {exc}"}


def _spawn_agy_cli_worker(
    *,
    agy_exe: str,
    issue_id: str,
    symbol: str,
    prompt: str,
    logs_dir: str,
    queue_path: str,
    timeout_sec: int = 300,
) -> bool:
    global _ACTIVE_CLI_WORKERS
    with _GUARD_LOCK:
        if _ACTIVE_CLI_WORKERS >= 1:
            return False
        _ACTIVE_CLI_WORKERS += 1

    def _run() -> None:
        global _ACTIVE_CLI_WORKERS
        try:
            os.makedirs(logs_dir, exist_ok=True)
            log_path = os.path.join(logs_dir, f"{issue_id}.log")
            agy_mode = os.getenv("ANTIGRAVITY_AUTOFIX_MODE", "auto").strip() or "auto"
            cmd = [
                agy_exe,
                "-p",
                prompt,
                "--mode",
                agy_mode,
                "--output-format",
                "text",
                "--print-timeout",
                f"{int(timeout_sec)}s",
            ]
            proc = subprocess.run(
                cmd,
                cwd=PROJECT_DIR,
                capture_output=True,
                text=True,
                timeout=timeout_sec + 30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
            )
            combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            with open(log_path, "w", encoding="utf-8") as f:
                f.write(combined)

            from tools.alert_dispatcher import dispatch_system_issue_alert
            needs_login = "Please sign in" in combined
            status_tag = "NEEDS_CLI_LOGIN" if needs_login else ("FIXED" if proc.returncode == 0 else "FAILED")
            _append_issue_record(queue_path, {
                "issue_id": issue_id,
                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "status": f"CLI_{status_tag}",
                "returncode": proc.returncode,
                "log_path": log_path,
            })
            summary_tail = combined.strip()[-600:] if combined.strip() else "No output."
            dispatch_system_issue_alert(
                alert_type=f"ANTIGRAVITY_AUTOFIX_{status_tag}",
                severity="WARNING" if proc.returncode != 0 or needs_login else "INFO",
                symbol=symbol,
                message=(
                    f"Antigravity auto-fix [{issue_id}] finished ({status_tag}, rc={proc.returncode}).\n"
                    f"{summary_tail}"
                ),
                metrics={"issue_id": issue_id, "returncode": proc.returncode},
                force=True,
            )
        except Exception as exc:
            logger.warning("Antigravity CLI worker failed for %s: %s", issue_id, exc)
        finally:
            with _GUARD_LOCK:
                _ACTIVE_CLI_WORKERS = max(0, _ACTIVE_CLI_WORKERS - 1)

    threading.Thread(target=_run, name=f"agy-autofix-{issue_id}", daemon=True).start()
    return True


def dispatch_issue_to_antigravity(
    *,
    alert_type: str,
    step_name: str,
    message: str,
    symbol: str = "PORTFOLIO",
    traceback_text: str = "",
    metrics: Optional[Dict[str, Any]] = None,
    cooldown_seconds: float = 1800.0,
    queue_path: str = DEFAULT_ISSUE_QUEUE_PATH,
    logs_dir: str = DEFAULT_FIX_LOGS_DIR,
    force: bool = False,
) -> Dict[str, Any]:
    """
    Queue an issue and non-blockingly hand it off to Antigravity to diagnose & fix.
    Disabled automatically during pytest runs unless `force=True` or `ENABLE_ANTIGRAVITY_AUTOFIX=1`.
    """
    sym = (symbol or "PORTFOLIO").strip().upper()
    issue_id = f"AGY_{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:6]}"
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    in_pytest = bool(os.getenv("PYTEST_CURRENT_TEST"))
    env_flag = os.getenv("ENABLE_ANTIGRAVITY_AUTOFIX", "").strip().lower()
    if in_pytest and not force and env_flag not in ("1", "true", "yes"):
        return {"status": "SKIPPED_PYTEST", "issue_id": issue_id}
    if env_flag in ("0", "false", "no") and not force:
        return {"status": "DISABLED", "issue_id": issue_id}

    dedup_key = (str(alert_type).upper(), sym, str(step_name))
    now_mono = time.monotonic()
    with _GUARD_LOCK:
        last_ts = _LAST_DISPATCH_TIMES.get(dedup_key)
        if not force and last_ts is not None and (now_mono - last_ts) < max(5.0, float(cooldown_seconds)):
            return {"status": "THROTTLED", "issue_id": issue_id, "dedup_key": dedup_key}
        _LAST_DISPATCH_TIMES[dedup_key] = now_mono

    prompt = _build_fix_prompt(
        issue_id=issue_id,
        alert_type=alert_type,
        symbol=sym,
        step_name=step_name,
        message=message,
        traceback_text=traceback_text,
    )
    record: Dict[str, Any] = {
        "issue_id": issue_id,
        "timestamp": now_iso,
        "alert_type": alert_type,
        "symbol": sym,
        "step_name": step_name,
        "message": message,
        "metrics": metrics or {},
        "traceback": (traceback_text or "")[-4000:],
        "status": "QUEUED",
    }

    # 1. Preferred: Antigravity ConversationService in the live desktop session
    model_name = os.getenv("ANTIGRAVITY_AUTOFIX_MODEL", "pro").strip() or "pro"
    ok_ls, ls_info = _create_ls_conversation(
        title=f"Auto-Fix [{sym}] {alert_type}",
        prompt=prompt,
        tags=["auto-fix", alert_type.lower()],
        model=model_name,
    )
    if ok_ls:
        record["status"] = "DISPATCHED_CONVERSATION_SERVICE"
        record["conversation_id"] = ls_info.get("conversation_id", "")
        _append_issue_record(queue_path, record)
        from tools.alert_dispatcher import dispatch_system_issue_alert
        dispatch_system_issue_alert(
            alert_type="ANTIGRAVITY_FIX_DISPATCHED",
            severity="INFO",
            symbol=sym,
            message=(
                f"Handed issue [{issue_id}] to Antigravity ConversationService "
                f"(conversation_id={record['conversation_id']})."
            ),
            metrics={"issue_id": issue_id, "conversation_id": record["conversation_id"]},
            force=True,
        )
        return record

    # 2. Fallback: Headless `agy -p` CLI worker
    agy_exe = _resolve_agy_exe()
    if agy_exe and _spawn_agy_cli_worker(
        agy_exe=agy_exe,
        issue_id=issue_id,
        symbol=sym,
        prompt=prompt,
        logs_dir=logs_dir,
        queue_path=queue_path,
    ):
        record["status"] = "DISPATCHED_AGY_CLI"
        record["ls_fallback_reason"] = ls_info.get("reason", "")
        _append_issue_record(queue_path, record)
        return record

    # 3. Durable local queue + Telegram notification
    record["status"] = "QUEUED_MANUAL"
    record["ls_reason"] = ls_info.get("reason", "")
    _append_issue_record(queue_path, record)
    return record
