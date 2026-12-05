"""Health alert thresholds, deduplication/recovery tracking, and snapshot classification."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ssh_updater.domain.models import ServerHealthSnapshot

DISK_WARN_PCT = 85
DISK_CRIT_PCT = 95
MEM_WARN_PCT = 90
MEM_CRIT_PCT = 95
SSL_WARN_DAYS = 14
SSL_CRIT_DAYS = 3
DEFAULT_ALERT_COOLDOWN_MIN = 60

_SEVERITY_RANK = {
    "healthy": 0,
    "warning": 1,
    "critical": 2,
    "offline": 3,
}


@dataclass(frozen=True)
class HealthThresholds:
    """Configurable health alert thresholds and notification cooldown."""

    disk_warn_pct: int = DISK_WARN_PCT
    disk_crit_pct: int = DISK_CRIT_PCT
    mem_warn_pct: int = MEM_WARN_PCT
    mem_crit_pct: int = MEM_CRIT_PCT
    ssl_warn_days: int = SSL_WARN_DAYS
    ssl_crit_days: int = SSL_CRIT_DAYS
    alert_cooldown_min: int = DEFAULT_ALERT_COOLDOWN_MIN


def validate_health_thresholds(thresholds: HealthThresholds) -> HealthThresholds:
    """Validate health threshold ranges and return normalized HealthThresholds."""
    try:
        dw = int(thresholds.disk_warn_pct)
        dc = int(thresholds.disk_crit_pct)
        mw = int(thresholds.mem_warn_pct)
        mc = int(thresholds.mem_crit_pct)
        sw = int(thresholds.ssl_warn_days)
        sc = int(thresholds.ssl_crit_days)
        cd = int(thresholds.alert_cooldown_min)
    except (TypeError, ValueError) as exc:
        raise ValueError("Health threshold values must be integers.") from exc

    if not (50 <= dw < dc <= 100):
        raise ValueError("Disk thresholds must satisfy 50 <= Warning < Critical <= 100.")
    if not (50 <= mw < mc <= 100):
        raise ValueError("RAM thresholds must satisfy 50 <= Warning < Critical <= 100.")
    if not (1 <= sc < sw <= 180):
        raise ValueError("SSL days thresholds must satisfy 1 <= Critical < Warning <= 180.")
    if not (0 <= cd <= 1440):
        raise ValueError("Alert cooldown must be between 0 and 1440 minutes.")

    return HealthThresholds(
        disk_warn_pct=dw,
        disk_crit_pct=dc,
        mem_warn_pct=mw,
        mem_crit_pct=mc,
        ssl_warn_days=sw,
        ssl_crit_days=sc,
        alert_cooldown_min=cd,
    )


def _safe_int(raw: str, default: int) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def load_health_thresholds(db: Any) -> HealthThresholds:
    """Load HealthThresholds from DatabaseStore app_settings with safe defaults."""
    raw = HealthThresholds(
        disk_warn_pct=_safe_int(db.get_setting("health_disk_warn", str(DISK_WARN_PCT)), DISK_WARN_PCT),
        disk_crit_pct=_safe_int(db.get_setting("health_disk_crit", str(DISK_CRIT_PCT)), DISK_CRIT_PCT),
        mem_warn_pct=_safe_int(db.get_setting("health_mem_warn", str(MEM_WARN_PCT)), MEM_WARN_PCT),
        mem_crit_pct=_safe_int(db.get_setting("health_mem_crit", str(MEM_CRIT_PCT)), MEM_CRIT_PCT),
        ssl_warn_days=_safe_int(db.get_setting("health_ssl_warn", str(SSL_WARN_DAYS)), SSL_WARN_DAYS),
        ssl_crit_days=_safe_int(db.get_setting("health_ssl_crit", str(SSL_CRIT_DAYS)), SSL_CRIT_DAYS),
        alert_cooldown_min=_safe_int(
            db.get_setting("health_alert_cooldown_min", str(DEFAULT_ALERT_COOLDOWN_MIN)),
            DEFAULT_ALERT_COOLDOWN_MIN,
        ),
    )
    try:
        return validate_health_thresholds(raw)
    except ValueError:
        return HealthThresholds()


def save_health_thresholds(db: Any, thresholds: HealthThresholds) -> None:
    """Validate and persist HealthThresholds into DatabaseStore app_settings."""
    norm = validate_health_thresholds(thresholds)
    db.set_setting("health_disk_warn", str(norm.disk_warn_pct))
    db.set_setting("health_disk_crit", str(norm.disk_crit_pct))
    db.set_setting("health_mem_warn", str(norm.mem_warn_pct))
    db.set_setting("health_mem_crit", str(norm.mem_crit_pct))
    db.set_setting("health_ssl_warn", str(norm.ssl_warn_days))
    db.set_setting("health_ssl_crit", str(norm.ssl_crit_days))
    db.set_setting("health_alert_cooldown_min", str(norm.alert_cooldown_min))


def classify_health_snapshot(
    snap: ServerHealthSnapshot,
    thresholds: HealthThresholds | None = None,
) -> tuple[str, str]:
    """Return (display_label, severity) where severity is offline|critical|warning|healthy."""
    if not snap.success:
        return "Offline", "offline"

    cfg = thresholds or HealthThresholds()
    ssl_days = getattr(snap, "ssl_min_days", None)
    if (
        snap.disk_used_pct >= cfg.disk_crit_pct
        or snap.mem_used_pct >= cfg.mem_crit_pct
        or (ssl_days is not None and ssl_days <= cfg.ssl_crit_days)
    ):
        return "Critical", "critical"

    if (
        snap.disk_used_pct >= cfg.disk_warn_pct
        or snap.mem_used_pct >= cfg.mem_warn_pct
        or (ssl_days is not None and ssl_days < cfg.ssl_warn_days)
    ):
        return "Warning", "warning"

    return "Healthy", "healthy"


def snapshot_alert_reasons(
    snap: ServerHealthSnapshot,
    thresholds: HealthThresholds | None = None,
) -> list[str]:
    """Return human-readable alert reasons for an offline/warning/critical snapshot."""
    if not snap.success:
        detail = snap.error_message or "Unreachable"
        return [f"Offline ({detail})"]

    cfg = thresholds or HealthThresholds()
    reasons: list[str] = []
    if snap.disk_used_pct >= cfg.disk_warn_pct:
        reasons.append(f"Disk {snap.disk_used_pct}%")
    if snap.mem_used_pct >= cfg.mem_warn_pct:
        reasons.append(f"RAM {snap.mem_used_pct}%")

    ssl_days = getattr(snap, "ssl_min_days", None)
    if ssl_days is not None and ssl_days < cfg.ssl_warn_days:
        if ssl_days < 0:
            reasons.append("SSL EXPIRED")
        else:
            reasons.append(f"SSL expires in {ssl_days}d")
    return reasons


def is_health_alert(
    snap: ServerHealthSnapshot,
    thresholds: HealthThresholds | None = None,
) -> bool:
    """Return True if snapshot is offline or breaches any warning/critical threshold."""
    _, severity = classify_health_snapshot(snap, thresholds=thresholds)
    return severity != "healthy"


def filter_deduplicated_health_alerts(
    snapshots: list[ServerHealthSnapshot],
    prev_states: dict[str, tuple[str, str]],
    thresholds: HealthThresholds | None = None,
    now: datetime | None = None,
) -> tuple[list[ServerHealthSnapshot], list[ServerHealthSnapshot], dict[str, tuple[str, str]]]:
    """Filter alerts with cooldown/escalation deduplication and detect recovered servers."""
    cfg = thresholds or HealthThresholds()
    ref_now = now or datetime.now()
    now_iso = ref_now.strftime("%Y-%m-%d %H:%M:%S")

    alerts_to_send: list[ServerHealthSnapshot] = []
    recovered: list[ServerHealthSnapshot] = []
    updated_states: dict[str, tuple[str, str]] = {}

    for snap in snapshots:
        _, cur_sev = classify_health_snapshot(snap, thresholds=cfg)
        prev_sev, prev_notified = prev_states.get(snap.alias, ("healthy", ""))

        if cur_sev != "healthy":
            should_notify = False
            if prev_sev == "healthy" or not prev_notified:
                should_notify = True
            elif _SEVERITY_RANK.get(cur_sev, 0) > _SEVERITY_RANK.get(prev_sev, 0):
                should_notify = True
            elif cfg.alert_cooldown_min == 0:
                should_notify = True
            else:
                try:
                    last_dt = datetime.fromisoformat(prev_notified)
                    elapsed_min = (ref_now - last_dt).total_seconds() / 60.0
                    should_notify = elapsed_min >= cfg.alert_cooldown_min
                except ValueError:
                    should_notify = True

            if should_notify:
                alerts_to_send.append(snap)
                updated_states[snap.alias] = (cur_sev, now_iso)
            else:
                updated_states[snap.alias] = (cur_sev, prev_notified)
        else:
            if prev_sev != "healthy":
                recovered.append(snap)
            updated_states[snap.alias] = ("healthy", "")

    return alerts_to_send, recovered, updated_states
