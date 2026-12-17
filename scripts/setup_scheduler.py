"""
scripts/setup_scheduler.py - Automated Task Scheduler Setup (Windows Task Scheduler / Cron)
Configures automated recurring execution for:
  1. Fast Risk Daemon: Logon + 15-min watchdog (scripts/fast_risk_daemon.py)
  2. EOD Audit & Reconciliation: Mon-Fri at 16:15 ET converted to local time (python -m tools.eod_report)
  3. Daily Market Shock & SEC Filing Alerts: Mon-Fri at 21:00 local time (tools/alerts.py)
  4. Weekly Research Briefing: Every Monday at 07:00 local time (scripts/weekly_briefing.py)
"""

from __future__ import annotations

import argparse
import datetime
import os
import platform
import subprocess
import sys
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
VENV_PYTHON = (
    os.path.join(PROJECT_DIR, ".venv", "Scripts", "python.exe")
    if platform.system() == "Windows"
    else os.path.join(PROJECT_DIR, ".venv", "bin", "python")
)
ET_TZ = ZoneInfo("America/New_York")


def _convert_et_hhmm_to_local(
    hour_et: int,
    minute_et: int,
    local_tz: Optional[datetime.tzinfo] = None,
) -> str:
    """Convert an America/New_York wall-clock HH:MM time to local OS HH:MM using today's date."""
    target_tz = local_tz or datetime.datetime.now().astimezone().tzinfo or ET_TZ
    now_et = datetime.datetime.now(ET_TZ)
    dt_et = now_et.replace(hour=int(hour_et), minute=int(minute_et), second=0, microsecond=0)
    dt_local = dt_et.astimezone(target_tz)
    return dt_local.strftime("%H:%M")


def build_scheduled_task_specs(
    repo_dir: str = PROJECT_DIR,
    et_offset_safe: bool = True,
    local_tz: Optional[datetime.tzinfo] = None,
) -> List[Dict[str, Any]]:
    """Build deterministic, non-mutating Task Scheduler specifications for all core services."""
    root = os.path.abspath(repo_dir)
    py_exe = os.path.join(root, ".venv", "Scripts", "python.exe")
    pyw_exe = os.path.join(root, ".venv", "Scripts", "pythonw.exe")
    daemon_script = os.path.join(root, "scripts", "fast_risk_daemon.py")
    weekly_script = os.path.join(root, "scripts", "weekly_briefing.py")
    alerts_script = os.path.join(root, "tools", "alerts.py")

    eod_at = _convert_et_hhmm_to_local(16, 15, local_tz=local_tz) if et_offset_safe else "16:15"

    return [
        {
            "task_name": "FastRiskDaemon",
            "execute": pyw_exe,
            "arguments": f'"{daemon_script}"',
            "working_directory": root,
            "trigger_type": "logon_and_watchdog",
            "watchdog_minutes": 15,
            "at_time": None,
            "days": None,
            "restart_count": 10,
            "restart_interval_minutes": 1,
            "execution_time_limit_seconds": 0,
            "description": "Meridian Fast Risk Daemon (1s risk stops + async 60s scan + Telegram bot)",
        },
        {
            "task_name": "Automated_EOD_Audit",
            "execute": py_exe,
            "arguments": "-m tools.eod_report",
            "working_directory": root,
            "trigger_type": "weekly",
            "days": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"],
            "at_time": eod_at,
            "restart_count": 3,
            "restart_interval_minutes": 1,
            "execution_time_limit_seconds": 0,
            "description": "Automated Weekday EOD Audit & Alpaca Reconciliation (16:15 ET)",
        },
        {
            "task_name": "Automated_WeeklyBriefing",
            "execute": py_exe,
            "arguments": f'"{weekly_script}"',
            "working_directory": root,
            "trigger_type": "weekly",
            "days": ["Monday"],
            "at_time": "07:00",
            "restart_count": 3,
            "restart_interval_minutes": 1,
            "execution_time_limit_seconds": 0,
            "description": "Automated Weekly Watchlist & Macro Briefing Generator",
        },
        {
            "task_name": "Automated_DailyAlerts",
            "execute": py_exe,
            "arguments": f'"{alerts_script}" check',
            "working_directory": root,
            "trigger_type": "weekly",
            "days": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"],
            "at_time": "21:00",
            "restart_count": 3,
            "restart_interval_minutes": 1,
            "execution_time_limit_seconds": 0,
            "description": "Automated Daily Filing & Price Shock Monitor",
        },
    ]


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def render_schedule_ps1(specs: List[Dict[str, Any]], repo_dir: Optional[str] = None) -> str:
    """Render valid Windows PowerShell Task Scheduler registration script from task specs."""
    working_dir = os.path.abspath(repo_dir or PROJECT_DIR)
    lines: List[str] = [
        "# schedule_tasks.ps1 - Automated Windows Task Scheduler Registration",
        "# Generated by scripts/setup_scheduler.py",
        "",
        f"$WorkingDir = {_ps_quote(working_dir)}",
        'Write-Host "==========================================================" -ForegroundColor Cyan',
        'Write-Host "Registering Hardened Meridian Research & Daemon Tasks..." -ForegroundColor Cyan',
        'Write-Host "==========================================================" -ForegroundColor Cyan',
        "",
    ]

    for idx, spec in enumerate(specs, start=1):
        var_prefix = f"Task{idx}"
        task_name = spec["task_name"]
        lines.append(f"# {idx}. {task_name}")
        lines.append(f"${var_prefix}Name = {_ps_quote(task_name)}")
        lines.append(
            f"${var_prefix}Action = New-ScheduledTaskAction -Execute {_ps_quote(spec['execute'])} "
            f"-Argument {_ps_quote(spec['arguments'])} -WorkingDirectory $WorkingDir"
        )
        if spec["trigger_type"] == "logon_and_watchdog":
            mins = int(spec.get("watchdog_minutes") or 15)
            lines.append(f"${var_prefix}TriggerLogon = New-ScheduledTaskTrigger -AtLogOn")
            lines.append(
                f"${var_prefix}TriggerWatchdog = New-ScheduledTaskTrigger -Once -At (Get-Date) "
                f"-RepetitionInterval (New-TimeSpan -Minutes {mins})"
            )
            trigger_arg = f"@(${var_prefix}TriggerLogon, ${var_prefix}TriggerWatchdog)"
        else:
            days_csv = ",".join(spec.get("days") or ["Monday"])
            lines.append(
                f"${var_prefix}Trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek {days_csv} -At {_ps_quote(spec['at_time'])}"
            )
            trigger_arg = f"${var_prefix}Trigger"

        rc = int(spec.get("restart_count") or 3)
        ri = int(spec.get("restart_interval_minutes") or 1)
        etl = int(spec.get("execution_time_limit_seconds") or 0)
        lines.append(
            f"${var_prefix}Settings = New-ScheduledTaskSettingsSet "
            f"-RestartCount {rc} "
            f"-RestartInterval (New-TimeSpan -Minutes {ri}) "
            f"-ExecutionTimeLimit (New-TimeSpan -Seconds {etl}) "
            f"-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable"
        )
        lines.append(
            f"Register-ScheduledTask -TaskName ${var_prefix}Name -Action ${var_prefix}Action "
            f"-Trigger {trigger_arg} -Settings ${var_prefix}Settings "
            f"-Description {_ps_quote(spec['description'])} -Force"
        )
        lines.append(f'Write-Host "[+] Task registered: {task_name}" -ForegroundColor Green')
        lines.append("")

    lines.append('Write-Host "`nAll automated tasks successfully scheduled." -ForegroundColor Cyan')
    return "\n".join(lines) + "\n"


def generate_windows_script(
    output_path: Optional[str] = None,
    *,
    repo_dir: Optional[str] = None,
    dry_run: bool = False,
) -> str:
    root = os.path.abspath(repo_dir or PROJECT_DIR)
    ps1_path = os.path.abspath(output_path or os.path.join(PROJECT_DIR, "scripts", "schedule_tasks.ps1"))
    specs = build_scheduled_task_specs(repo_dir=root)
    ps1_content = render_schedule_ps1(specs, repo_dir=root)
    if dry_run:
        return ps1_content
    os.makedirs(os.path.dirname(ps1_path), exist_ok=True)
    with open(ps1_path, "w", encoding="utf-8") as f:
        f.write(ps1_content)
    return ps1_path


def generate_cron_snippet(output_path: Optional[str] = None, *, dry_run: bool = False) -> str:
    weekly_script = os.path.join(PROJECT_DIR, "scripts", "weekly_briefing.py")
    alerts_script = os.path.join(PROJECT_DIR, "tools", "alerts.py")
    daemon_script = os.path.join(PROJECT_DIR, "scripts", "fast_risk_daemon.py")
    log_dir = os.path.join(PROJECT_DIR, "reports")

    cron_text = f"""# --- Automated Financial Research Cron Jobs ---
@reboot cd {PROJECT_DIR} && {VENV_PYTHON} {daemon_script} >> {log_dir}/cron_daemon.log 2>&1
15 21 * * 1-5 cd {PROJECT_DIR} && {VENV_PYTHON} -m tools.eod_report >> {log_dir}/cron_eod.log 2>&1
0 7 * * 1 cd {PROJECT_DIR} && {VENV_PYTHON} {weekly_script} >> {log_dir}/cron_briefing.log 2>&1
0 21 * * 1-5 cd {PROJECT_DIR} && {VENV_PYTHON} {alerts_script} check >> {log_dir}/cron_alerts.log 2>&1
# ----------------------------------------------------------
"""
    if dry_run:
        return cron_text
    cron_path = os.path.abspath(output_path or os.path.join(PROJECT_DIR, "scripts", "crontab.txt"))
    with open(cron_path, "w", encoding="utf-8") as f:
        f.write(cron_text)
    return cron_path


def main():
    parser = argparse.ArgumentParser(description="Automated Task Scheduler Setup")
    parser.add_argument("--install", action="store_true", help="Automatically register tasks with the operating system")
    parser.add_argument("--dry-run", action="store_true", help="Print generated schedule without writing files")
    parser.add_argument("--output", default=None, help="Optional output file path for generated schedule script")
    parser.add_argument("--repo-dir", default=None, help="Optional repository path for task WorkingDirectory")
    args = parser.parse_args()

    os_type = platform.system()
    print("=" * 60)
    print(f"AUTOMATED TASK SCHEDULER SETUP (OS: {os_type})")
    print("=" * 60)

    if os_type == "Windows":
        ps1_out = generate_windows_script(output_path=args.output, repo_dir=args.repo_dir, dry_run=bool(args.dry_run))
        if args.dry_run:
            print(ps1_out)
            return
        print(f"Generated Windows PowerShell task registration script: {ps1_out}")
        if args.install:
            print("\nExecuting registration via PowerShell...")
            res = subprocess.run(
                ["powershell.exe", "-ExecutionPolicy", "Bypass", "-File", ps1_out],
                capture_output=True,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
            )
            print(res.stdout)
            if res.returncode != 0:
                print(f"Warning: {res.stderr}")
        else:
            print("\nTo install automatically, run:")
            print("  .\\.venv\\Scripts\\python.exe scripts\\setup_scheduler.py --install")
    else:
        cron_out = generate_cron_snippet(output_path=args.output, dry_run=bool(args.dry_run))
        if args.dry_run:
            print(cron_out)
            return
        print(f"Generated Crontab configuration file: {cron_out}")


if __name__ == "__main__":
    main()
