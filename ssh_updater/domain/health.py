"""Health alert thresholds and pure snapshot classification helpers."""

from __future__ import annotations

from ssh_updater.domain.models import ServerHealthSnapshot

DISK_WARN_PCT = 85
DISK_CRIT_PCT = 95
MEM_WARN_PCT = 90
MEM_CRIT_PCT = 95
SSL_WARN_DAYS = 14
SSL_CRIT_DAYS = 3


def classify_health_snapshot(snap: ServerHealthSnapshot) -> tuple[str, str]:
    """Return (display_label, severity) where severity is offline|critical|warning|healthy."""
    if not snap.success:
        return "Offline", "offline"

    ssl_days = getattr(snap, "ssl_min_days", None)
    if (
        snap.disk_used_pct >= DISK_CRIT_PCT
        or snap.mem_used_pct >= MEM_CRIT_PCT
        or (ssl_days is not None and ssl_days <= SSL_CRIT_DAYS)
    ):
        return "Critical", "critical"

    if (
        snap.disk_used_pct >= DISK_WARN_PCT
        or snap.mem_used_pct >= MEM_WARN_PCT
        or (ssl_days is not None and ssl_days < SSL_WARN_DAYS)
    ):
        return "Warning", "warning"

    return "Healthy", "healthy"


def snapshot_alert_reasons(snap: ServerHealthSnapshot) -> list[str]:
    """Return human-readable alert reasons for an offline/warning/critical snapshot."""
    if not snap.success:
        detail = snap.error_message or "Unreachable"
        return [f"Offline ({detail})"]

    reasons: list[str] = []
    if snap.disk_used_pct >= DISK_WARN_PCT:
        reasons.append(f"Disk {snap.disk_used_pct}%")
    if snap.mem_used_pct >= MEM_WARN_PCT:
        reasons.append(f"RAM {snap.mem_used_pct}%")

    ssl_days = getattr(snap, "ssl_min_days", None)
    if ssl_days is not None and ssl_days < SSL_WARN_DAYS:
        if ssl_days < 0:
            reasons.append("SSL EXPIRED")
        else:
            reasons.append(f"SSL expires in {ssl_days}d")
    return reasons


def is_health_alert(snap: ServerHealthSnapshot) -> bool:
    """Return True if snapshot is offline or breaches any warning/critical threshold."""
    _, severity = classify_health_snapshot(snap)
    return severity != "healthy"
