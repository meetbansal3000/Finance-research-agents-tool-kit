"""
tests/test_scheduler_scripts.py
Tests for Task 1.2 hardened Windows Task Scheduler generation & dry-run safety.
"""

from __future__ import annotations

import subprocess
import sys
from zoneinfo import ZoneInfo

from scripts import setup_scheduler


def test_build_scheduled_task_specs_includes_daemon_and_eod_audit(tmp_path):
    specs = setup_scheduler.build_scheduled_task_specs(
        repo_dir=str(tmp_path),
        et_offset_safe=True,
        local_tz=ZoneInfo("UTC"),
    )
    by_name = {s["task_name"]: s for s in specs}
    assert "FastRiskDaemon" in by_name
    assert "Automated_EOD_Audit" in by_name
    assert "Automated_DailyAlerts" in by_name
    assert "Automated_WeeklyBriefing" in by_name

    daemon_spec = by_name["FastRiskDaemon"]
    assert "fast_risk_daemon.py" in daemon_spec["arguments"]
    assert daemon_spec["restart_count"] >= 3
    assert daemon_spec["execution_time_limit_seconds"] == 0
    assert daemon_spec["trigger_type"] == "logon_and_watchdog"

    # 16:15 ET in UTC during standard time (Dec) is 21:15 UTC; during EDT is 20:15 UTC.
    eod_spec = by_name["Automated_EOD_Audit"]
    assert "-m tools.eod_report" in eod_spec["arguments"]
    assert "--persist" not in eod_spec["arguments"]
    assert eod_spec["at_time"] in ("20:15", "21:15")


def test_render_schedule_ps1_parses_cleanly_in_powershell(tmp_path):
    specs = setup_scheduler.build_scheduled_task_specs(
        repo_dir=r"D:\AI-Workspace\finance agents for research",
        local_tz=ZoneInfo("America/New_York"),
    )
    ps1_text = setup_scheduler.render_schedule_ps1(specs, repo_dir=r"D:\AI-Workspace\finance agents for research")
    assert "New-ScheduledTaskSettingsSet" in ps1_text
    assert "(New-TimeSpan -Seconds 0)" in ps1_text
    assert "(New-TimeSpan -Minutes 1)" in ps1_text
    assert "FastRiskDaemon" in ps1_text
    assert "Automated_EOD_Audit" in ps1_text

    if sys.platform == "win32":
        probe_file = tmp_path / "test_schedule.ps1"
        probe_file.write_text(ps1_text, encoding="utf-8")
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                (
                    f"$errors = $null; "
                    f"[void][System.Management.Automation.Language.Parser]::ParseFile('{probe_file}', [ref]$null, [ref]$errors); "
                    "if ($errors -and $errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_.Message }; exit 1 }"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, f"PowerShell syntax errors: {proc.stderr}"


def test_dry_run_does_not_modify_repo_schedule_file(tmp_path, monkeypatch, capsys):
    ps1_orig = tmp_path / "schedule_tasks.ps1"
    ps1_orig.write_text("# original", encoding="utf-8")
    monkeypatch.setattr(setup_scheduler, "PROJECT_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["setup_scheduler.py", "--dry-run"])

    monkeypatch.setattr(setup_scheduler.platform, "system", lambda: "Windows")
    setup_scheduler.main()
    win_out = capsys.readouterr().out
    assert "FastRiskDaemon" in win_out
    assert ps1_orig.read_text(encoding="utf-8") == "# original"

    monkeypatch.setattr(setup_scheduler.platform, "system", lambda: "Linux")
    setup_scheduler.main()
    linux_out = capsys.readouterr().out
    assert "fast_risk_daemon.py" in linux_out
    assert "tools.eod_report" in linux_out
    assert not (tmp_path / "crontab.txt").exists()
