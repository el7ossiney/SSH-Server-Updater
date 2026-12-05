"""Maintenance window validation and scheduling guard for safe automated updates."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from typing import Any

WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


@dataclass(frozen=True)
class MaintenanceWindow:
    """Allowed update window (supports overnight windows crossing midnight)."""

    enabled: bool = False
    start_hhmm: str = "02:00"
    end_hhmm: str = "05:00"
    days: tuple[str, ...] = WEEKDAYS


def parse_hhmm(raw: str) -> int:
    """Validate HH:MM string and return minutes since midnight (0..1439)."""
    clean = (raw or "").strip()
    match = _TIME_RE.match(clean)
    if not match:
        raise ValueError("Time must be in 24-hour HH:MM format (00:00 to 23:59).")
    return int(match.group(1)) * 60 + int(match.group(2))


def validate_days(days: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """Validate weekday codes and return normalized tuple in WEEKDAYS order."""
    normalized = {str(d or "").strip().upper() for d in days if str(d or "").strip()}
    invalid = normalized - set(WEEKDAYS)
    if invalid:
        raise ValueError(f"Unsupported weekday code(s): {', '.join(sorted(invalid))}")
    ordered = tuple(d for d in WEEKDAYS if d in normalized)
    if not ordered:
        raise ValueError("Select at least one allowed day for the maintenance window.")
    return ordered


def validate_window(window: MaintenanceWindow) -> MaintenanceWindow:
    """Validate MaintenanceWindow fields and return normalized instance."""
    start_clean = (window.start_hhmm or "").strip()
    end_clean = (window.end_hhmm or "").strip()
    start_min = parse_hhmm(start_clean)
    end_min = parse_hhmm(end_clean)
    if window.enabled and start_min == end_min:
        raise ValueError("Maintenance start and end times cannot be identical.")
    norm_days = validate_days(window.days)
    return MaintenanceWindow(
        enabled=bool(window.enabled),
        start_hhmm=start_clean,
        end_hhmm=end_clean,
        days=norm_days,
    )


def is_within_window(
    window: MaintenanceWindow,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Return (allowed, reason) checking whether `now` falls inside the maintenance window."""
    if not window.enabled:
        return True, "Maintenance window disabled."

    norm = validate_window(window)
    current_dt = now or datetime.now()
    cur_min = current_dt.hour * 60 + current_dt.minute
    start_min = parse_hhmm(norm.start_hhmm)
    end_min = parse_hhmm(norm.end_hhmm)
    today_code = WEEKDAYS[current_dt.weekday()]
    yesterday_code = WEEKDAYS[(current_dt - timedelta(days=1)).weekday()]

    if start_min < end_min:
        in_window = (today_code in norm.days) and (start_min <= cur_min < end_min)
    else:
        # Overnight window (e.g. 22:00 -> 04:00)
        in_window = (
            (today_code in norm.days and cur_min >= start_min)
            or (yesterday_code in norm.days and cur_min < end_min)
        )

    days_label = ", ".join(norm.days)
    if in_window:
        return True, f"Inside maintenance window ({norm.start_hhmm}-{norm.end_hhmm})."
    return (
        False,
        f"Outside maintenance window ({norm.start_hhmm}-{norm.end_hhmm} on {days_label}).",
    )


def load_maintenance_window(db: Any) -> MaintenanceWindow:
    """Load MaintenanceWindow from DatabaseStore app_settings."""
    enabled = db.get_setting("maint_enabled", "0") == "1"
    start_hhmm = db.get_setting("maint_start", "02:00") or "02:00"
    end_hhmm = db.get_setting("maint_end", "05:00") or "05:00"
    raw_days = db.get_setting("maint_days", ",".join(WEEKDAYS)) or ",".join(WEEKDAYS)
    days = tuple(d.strip().upper() for d in raw_days.split(",") if d.strip() in WEEKDAYS)
    if not days:
        days = WEEKDAYS
    return MaintenanceWindow(
        enabled=enabled,
        start_hhmm=start_hhmm,
        end_hhmm=end_hhmm,
        days=days,
    )


def save_maintenance_window(db: Any, window: MaintenanceWindow) -> None:
    """Validate and persist MaintenanceWindow into DatabaseStore app_settings."""
    norm = validate_window(window)
    db.set_setting("maint_enabled", "1" if norm.enabled else "0")
    db.set_setting("maint_start", norm.start_hhmm)
    db.set_setting("maint_end", norm.end_hhmm)
    db.set_setting("maint_days", ",".join(norm.days))
