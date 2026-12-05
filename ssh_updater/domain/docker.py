"""Docker container inspection, log tailing, and safe restart helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
import re

_SAFE_CONTAINER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


@dataclass
class DockerContainer:
    """Observed state of a single Docker container."""

    container_id: str
    name: str
    image: str
    state: str
    status: str


@dataclass
class DockerSnapshot:
    """Snapshot of Docker containers on a target server."""

    alias: str
    success: bool
    docker_available: bool = True
    containers: list[DockerContainer] = field(default_factory=list)
    error_message: str = ""


def validate_container_name(name: str) -> str:
    """Validate a Docker container name or ID strictly to prevent shell injection."""
    clean = (name or "").strip()
    if not clean or ".." in clean or not _SAFE_CONTAINER_RE.match(clean):
        raise ValueError(
            "Invalid container name/ID. Use letters, digits, or _ . - only."
        )
    return clean


def build_docker_inspect_script() -> str:
    """Return single-line POSIX sh script (no single quotes) listing Docker containers."""
    return (
        'if ! command -v docker >/dev/null 2>&1; then echo "__NO_DOCKER__"; exit 0; fi; '
        'docker ps -a --format "{{.ID}}|{{.Names}}|{{.Image}}|{{.State}}|{{.Status}}" | '
        "head -n 100 | "
        'while IFS= read -r row; do if [ -n "$row" ]; then echo "__DOCKER__:$row"; fi; done'
    )


def build_docker_logs_script(container_name: str, lines: int = 50) -> str:
    """Return POSIX command reading the last N lines of docker logs for a container."""
    cname = validate_container_name(container_name)
    count = max(1, min(int(lines), 200))
    return (
        'if ! command -v docker >/dev/null 2>&1; then '
        'echo "docker is not available on this server." >&2; exit 1; fi; '
        f"docker logs --tail {count} {cname} 2>&1"
    )


def build_docker_restart_script(container_name: str) -> str:
    """Return POSIX command safely restarting a validated Docker container."""
    cname = validate_container_name(container_name)
    return f"docker restart {cname}"


def parse_docker_output(
    alias: str,
    stdout: str,
    exit_code: int,
    error_message: str = "",
) -> DockerSnapshot:
    """Parse __NO_DOCKER__ and __DOCKER__ markers into DockerSnapshot."""
    if exit_code != 0:
        return DockerSnapshot(
            alias=alias,
            success=False,
            error_message=error_message or f"Docker inspection failed (exit code {exit_code}).",
        )

    docker_available = True
    containers: list[DockerContainer] = []
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line == "__NO_DOCKER__":
            docker_available = False
            continue
        if line.startswith("__DOCKER__:"):
            payload = line.split(":", 1)[1]
            parts = payload.split("|", 4)
            if len(parts) < 2:
                continue
            cid = parts[0].strip()
            name = parts[1].strip()
            image = parts[2].strip() if len(parts) > 2 else ""
            state = parts[3].strip() if len(parts) > 3 else ""
            status = parts[4].strip() if len(parts) > 4 else ""
            containers.append(
                DockerContainer(
                    container_id=cid,
                    name=name,
                    image=image,
                    state=state,
                    status=status,
                )
            )

    return DockerSnapshot(
        alias=alias,
        success=True,
        docker_available=docker_available,
        containers=containers,
    )
