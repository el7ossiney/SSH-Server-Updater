"""Cross-platform OS scheduler integration (Windows Task Scheduler & POSIX crontab)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import shlex
import subprocess
import sys
from typing import Any, Callable

from ssh_updater import resolve_app_dir

DEFAULT_UPDATE_TASK_NAME = "SSHServerUpdater"
DEFAULT_HEALTH_TASK_NAME = "SSHServerUpdater-Health"

_VALID_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_VALID_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_VALID_CADENCES = ("daily", "weekly", "hourly")
_FORBIDDEN_GROUP_CHARS = set(';&|`$<>%"\'\\')
_WEEKDAY_TO_CRON = {
    "SUN": "0",
    "MON": "1",
    "TUE": "2",
    "WED": "3",
    "THU": "4",
    "FRI": "5",
    "SAT": "6",
}


@dataclass(frozen=True)
class ScheduleSpec:
    """Configuration for a scheduled headless update, check, or health-alert run."""

    name: str = DEFAULT_UPDATE_TASK_NAME
    cadence: str = "daily"
    time_hhmm: str = "03:00"
    weekday: str = "SUN"
    group: str = ""
    check_only: bool = True
    security_only: bool = False
    canary: bool = False
    stop_on_error: bool = False
    notify: bool = True
    health_check: bool = False


def validate_schedule_name(name: str) -> str:
    clean = (name or "").strip()
    if not _VALID_NAME_RE.match(clean):
        raise ValueError("Schedule name must be 1-64 chars (letters, digits, '-' or '_').")
    return clean


def validate_time_hhmm(time_hhmm: str) -> tuple[int, int]:
    clean = (time_hhmm or "").strip()
    match = _VALID_TIME_RE.match(clean)
    if not match:
        raise ValueError("Time must be in 24-hour HH:MM format (00:00 to 23:59).")
    return int(match.group(1)), int(match.group(2))


def validate_cadence(cadence: str) -> str:
    clean = (cadence or "").strip().lower()
    if clean not in _VALID_CADENCES:
        raise ValueError("Cadence must be one of: daily, weekly, hourly.")
    return clean


def validate_weekday(weekday: str) -> str:
    clean = (weekday or "").strip().upper()
    if clean not in _WEEKDAY_TO_CRON:
        raise ValueError("Weekday must be one of: MON, TUE, WED, THU, FRI, SAT, SUN.")
    return clean


def validate_schedule_group(group: str) -> str:
    """Validate optional schedule group filter against control and shell metacharacters."""
    clean = (group or "").strip()
    if not clean or clean == "All Groups":
        return ""
    if len(clean) > 64:
        raise ValueError("Schedule group name must be 64 characters or fewer.")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_GROUP_CHARS for ch in clean):
        raise ValueError("Schedule group name contains disallowed control or shell characters.")
    return clean


def build_headless_args(spec: ScheduleSpec) -> list[str]:
    """Build headless CLI flags matching ScheduleSpec."""
    args = ["--headless"]
    if spec.health_check:
        args.append("--health-check")
    else:
        if spec.check_only:
            args.append("--check-only")
        if spec.security_only:
            args.append("--security-only")
        if spec.canary:
            args.append("--canary")
        if spec.stop_on_error:
            args.append("--stop-on-error")
    if spec.notify:
        args.append("--notify")
    clean_group = validate_schedule_group(spec.group)
    if clean_group:
        args.extend(["--group", clean_group])
    return args


def build_command_parts(
    spec: ScheduleSpec,
    executable: str | None = None,
    main_script: Path | None = None,
) -> list[str]:
    """Return argv command parts to launch headless CLI cleanly in source or frozen mode."""
    exe = executable or sys.executable
    args = build_headless_args(spec)
    if main_script is not None:
        return [exe, str(main_script), *args]
    if getattr(sys, "frozen", False):
        return [exe, *args]
    script_path = resolve_app_dir() / "main.py"
    return [exe, str(script_path), *args]


def _run_os_cmd(
    run_fn: Callable[..., Any],
    cmd: list[str],
    input_text: str | None = None,
) -> Any:
    kwargs: dict[str, Any] = {"capture_output": True, "text": True}
    if input_text is not None:
        kwargs["input"] = input_text
    if run_fn is subprocess.run and sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return run_fn(cmd, **kwargs)


def _cron_marker(name: str) -> str:
    return f"# SSH-SERVER-UPDATER:{name}"


def _cron_expression(cadence: str, hour: int, minute: int, weekday: str) -> str:
    if cadence == "hourly":
        return f"{minute} * * * *"
    if cadence == "weekly":
        return f"{minute} {hour} * * {_WEEKDAY_TO_CRON[weekday]}"
    return f"{minute} {hour} * * *"


def install_schedule(
    spec: ScheduleSpec,
    run_fn: Callable[..., Any] = subprocess.run,
    platform: str | None = None,
    executable: str | None = None,
    main_script: Path | None = None,
) -> tuple[bool, str]:
    """Create or update a scheduled headless run in Windows Task Scheduler or crontab."""
    name = validate_schedule_name(spec.name)
    cadence = validate_cadence(spec.cadence)
    hour, minute = validate_time_hhmm(spec.time_hhmm)
    weekday = validate_weekday(spec.weekday)
    target_platform = platform or sys.platform
    cmd_parts = build_command_parts(spec, executable=executable, main_script=main_script)

    try:
        if target_platform == "win32":
            tr_cmd = subprocess.list2cmdline(cmd_parts)
            schtasks_cmd = [
                "schtasks",
                "/Create",
                "/TN",
                name,
                "/SC",
                cadence.upper(),
            ]
            if cadence == "weekly":
                schtasks_cmd.extend(["/D", weekday])
            if cadence in ("daily", "weekly"):
                schtasks_cmd.extend(["/ST", f"{hour:02d}:{minute:02d}"])
            schtasks_cmd.extend(["/TR", tr_cmd, "/F"])
            proc = _run_os_cmd(run_fn, schtasks_cmd)
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                return False, f"Failed to create scheduled task: {err or f'exit code {proc.returncode}'}"
            return True, f"Windows scheduled task '{name}' ({cadence}) saved."

        # POSIX crontab (Linux / macOS)
        marker = _cron_marker(name)
        read_proc = _run_os_cmd(run_fn, ["crontab", "-l"])
        existing_lines: list[str] = []
        if read_proc.returncode == 0 and read_proc.stdout:
            existing_lines = [
                line
                for line in read_proc.stdout.splitlines()
                if marker not in line
            ]
        expr = _cron_expression(cadence, hour, minute, weekday)
        cron_line = f"{expr} {shlex.join(cmd_parts)} {marker}"
        new_crontab = "\n".join([*existing_lines, cron_line]).strip() + "\n"
        write_proc = _run_os_cmd(run_fn, ["crontab", "-"], input_text=new_crontab)
        if write_proc.returncode != 0:
            err = (write_proc.stderr or write_proc.stdout or "").strip()
            return False, f"Failed to update crontab: {err or f'exit code {write_proc.returncode}'}"
        return True, f"Cron job '{name}' ({expr}) saved."
    except FileNotFoundError as exc:
        return False, f"Scheduler command not found: {exc.filename or exc}"
    except Exception as exc:
        return False, f"Scheduler error: {exc}"


def remove_schedule(
    name: str = "SSHServerUpdater",
    run_fn: Callable[..., Any] = subprocess.run,
    platform: str | None = None,
) -> tuple[bool, str]:
    """Remove an existing scheduled task or cron entry."""
    clean_name = validate_schedule_name(name)
    target_platform = platform or sys.platform
    try:
        if target_platform == "win32":
            proc = _run_os_cmd(run_fn, ["schtasks", "/Delete", "/TN", clean_name, "/F"])
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                return False, f"Could not remove scheduled task '{clean_name}': {err or f'exit code {proc.returncode}'}"
            return True, f"Windows scheduled task '{clean_name}' removed."

        marker = _cron_marker(clean_name)
        read_proc = _run_os_cmd(run_fn, ["crontab", "-l"])
        if read_proc.returncode != 0:
            return False, f"No crontab entry found for '{clean_name}'."
        lines = read_proc.stdout.splitlines()
        filtered = [line for line in lines if marker not in line]
        if len(filtered) == len(lines):
            return False, f"Cron entry '{clean_name}' was not found."
        new_crontab = ("\n".join(filtered).strip() + "\n") if filtered else ""
        write_proc = _run_os_cmd(run_fn, ["crontab", "-"], input_text=new_crontab)
        if write_proc.returncode != 0:
            err = (write_proc.stderr or write_proc.stdout or "").strip()
            return False, f"Failed to update crontab: {err or f'exit code {write_proc.returncode}'}"
        return True, f"Cron job '{clean_name}' removed."
    except FileNotFoundError as exc:
        return False, f"Scheduler command not found: {exc.filename or exc}"
    except Exception as exc:
        return False, f"Scheduler error: {exc}"


def query_schedule(
    name: str = "SSHServerUpdater",
    run_fn: Callable[..., Any] = subprocess.run,
    platform: str | None = None,
) -> tuple[bool, str]:
    """Check whether the scheduled task or cron entry currently exists."""
    clean_name = validate_schedule_name(name)
    target_platform = platform or sys.platform
    try:
        if target_platform == "win32":
            proc = _run_os_cmd(run_fn, ["schtasks", "/Query", "/TN", clean_name])
            if proc.returncode == 0:
                return True, f"Active Windows scheduled task '{clean_name}'."
            return False, f"No active Windows scheduled task '{clean_name}'."

        marker = _cron_marker(clean_name)
        proc = _run_os_cmd(run_fn, ["crontab", "-l"])
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if marker in line:
                    return True, line.replace(marker, "").strip()
        return False, f"No active cron entry '{clean_name}'."
    except FileNotFoundError as exc:
        return False, f"Scheduler command not found: {exc.filename or exc}"
    except Exception as exc:
        return False, f"Scheduler error: {exc}"
