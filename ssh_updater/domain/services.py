"""Systemd service inspection, journalctl log tailing, and safe restart helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
import re

DEFAULT_MONITORED_SERVICES: tuple[str, ...] = (
    "nginx",
    "apache2",
    "caddy",
    "docker",
    "postgresql",
    "mysql",
    "mariadb",
    "redis",
    "redis-server",
    "supervisor",
    "ssh",
    "sshd",
    "cron",
)

SENSITIVE_SERVICES: frozenset[str] = frozenset(
    {"ssh", "sshd", "networking", "NetworkManager", "systemd-networkd"}
)

_SAFE_SERVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._:-]{0,127}$")


@dataclass
class ServiceStatus:
    """Observed systemd state of a single service unit."""

    name: str
    active_state: str
    sub_state: str = ""
    is_failed: bool = False


@dataclass
class ServicesSnapshot:
    """Snapshot of monitored services and failed systemd units on a server."""

    alias: str
    success: bool
    systemd_available: bool = True
    services: list[ServiceStatus] = field(default_factory=list)
    failed_units: list[str] = field(default_factory=list)
    error_message: str = ""


def validate_service_name(name: str) -> str:
    """Validate a systemd unit/service name strictly to prevent shell injection."""
    clean = (name or "").strip()
    if not clean or ".." in clean or not _SAFE_SERVICE_RE.match(clean):
        raise ValueError(
            "Invalid service name. Use letters, digits, or @ . _ : - only."
        )
    return clean


def build_services_inspect_script(
    services: tuple[str, ...] = DEFAULT_MONITORED_SERVICES,
) -> str:
    """Return single-line POSIX sh script (no single quotes) inspecting services and failed units."""
    validated = [validate_service_name(svc) for svc in services]
    svc_list = " ".join(validated)
    return (
        'if ! command -v systemctl >/dev/null 2>&1; then echo "__NO_SYSTEMD__"; exit 0; fi; '
        f"for s in {svc_list}; do "
        'OUT=$(systemctl show -p LoadState -p ActiveState -p SubState "$s" 2>/dev/null || true); '
        'LS=""; AS=""; SS=""; '
        "for kv in $OUT; do "
        'case "$kv" in '
        "LoadState=*) LS=${kv#LoadState=} ;; "
        "ActiveState=*) AS=${kv#ActiveState=} ;; "
        "SubState=*) SS=${kv#SubState=} ;; "
        "esac; "
        "done; "
        'if [ -n "$LS" ] && [ "$LS" != "not-found" ]; then '
        'echo "__SVC__:$s|${AS:-unknown}|${SS:-}"; '
        "fi; "
        "done; "
        "systemctl --failed --no-legend --plain --no-pager 2>/dev/null | head -n 50 | "
        "while read -r unit _load active sub _rest; do "
        'if [ -n "$unit" ]; then echo "__FAILED_UNIT__:$unit|$active|$sub"; fi; '
        "done"
    )


def build_service_logs_script(service_name: str, lines: int = 50) -> str:
    """Return POSIX command reading the last N journalctl lines for a validated service."""
    svc = validate_service_name(service_name)
    count = max(1, min(int(lines), 200))
    return (
        'if ! command -v journalctl >/dev/null 2>&1; then '
        'echo "journalctl is not available on this server." >&2; exit 1; fi; '
        f"journalctl -u {svc} -n {count} --no-pager"
    )


def build_service_restart_script(service_name: str) -> str:
    """Return POSIX command safely restarting a validated systemd service."""
    svc = validate_service_name(service_name)
    return f"systemctl restart {svc} && systemctl is-active {svc}"


def parse_services_output(
    alias: str,
    stdout: str,
    exit_code: int,
    error_message: str = "",
) -> ServicesSnapshot:
    """Parse __NO_SYSTEMD__, __SVC__, and __FAILED_UNIT__ markers into ServicesSnapshot."""
    if exit_code != 0:
        return ServicesSnapshot(
            alias=alias,
            success=False,
            error_message=error_message or f"Service inspection failed (exit code {exit_code}).",
        )

    systemd_available = True
    services: list[ServiceStatus] = []
    failed_units: list[str] = []
    seen_svcs: set[str] = set()

    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line == "__NO_SYSTEMD__":
            systemd_available = False
            continue
        if line.startswith("__SVC__:"):
            payload = line.split(":", 1)[1]
            parts = payload.split("|")
            name = parts[0].strip()
            active = parts[1].strip() if len(parts) > 1 else "unknown"
            sub = parts[2].strip() if len(parts) > 2 else ""
            if name and name not in seen_svcs:
                seen_svcs.add(name)
                services.append(
                    ServiceStatus(
                        name=name,
                        active_state=active,
                        sub_state=sub,
                        is_failed=(active == "failed"),
                    )
                )
        elif line.startswith("__FAILED_UNIT__:"):
            payload = line.split(":", 1)[1].strip()
            unit_name = payload.split("|", 1)[0].strip()
            if unit_name and unit_name not in failed_units:
                failed_units.append(unit_name)

    return ServicesSnapshot(
        alias=alias,
        success=True,
        systemd_available=systemd_available,
        services=services,
        failed_units=failed_units,
    )
