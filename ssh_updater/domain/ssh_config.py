"""Runtime SSH connection timeout, keepalive, and retry configuration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SshRuntimeSettings:
    """Validated SSH connection timeout, keepalive, and pre-connect retry settings."""

    connect_timeout: int = 15
    max_retries: int = 1
    retry_delay_sec: float = 2.0
    server_alive_interval: int = 30


def validate_ssh_runtime_settings(settings: SshRuntimeSettings) -> SshRuntimeSettings:
    """Validate bounds for SSH runtime settings and return normalized instance."""
    try:
        timeout = int(settings.connect_timeout)
        retries = int(settings.max_retries)
        delay = float(settings.retry_delay_sec)
        keepalive = int(settings.server_alive_interval)
    except (TypeError, ValueError) as exc:
        raise ValueError("SSH connection settings must be numeric.") from exc

    if not 5 <= timeout <= 60:
        raise ValueError("SSH Connect Timeout must be between 5 and 60 seconds.")
    if not 0 <= retries <= 2:
        raise ValueError("Transient retry count must be between 0 and 2.")
    if not 0.5 <= delay <= 10.0:
        raise ValueError("Retry delay must be between 0.5 and 10.0 seconds.")
    if not 0 <= keepalive <= 120:
        raise ValueError("ServerAliveInterval must be between 0 and 120 seconds (0 disables).")

    return SshRuntimeSettings(
        connect_timeout=timeout,
        max_retries=retries,
        retry_delay_sec=delay,
        server_alive_interval=keepalive,
    )


def _safe_int(raw: str, default: int) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _safe_float(raw: str, default: float) -> float:
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return default


def load_ssh_runtime_settings(db: Any) -> SshRuntimeSettings:
    """Load SshRuntimeSettings from DatabaseStore app_settings with safe defaults."""
    raw = SshRuntimeSettings(
        connect_timeout=_safe_int(db.get_setting("ssh_connect_timeout", "15"), 15),
        max_retries=_safe_int(db.get_setting("ssh_max_retries", "1"), 1),
        retry_delay_sec=_safe_float(db.get_setting("ssh_retry_delay_sec", "2.0"), 2.0),
        server_alive_interval=_safe_int(db.get_setting("ssh_server_alive_interval", "30"), 30),
    )
    try:
        return validate_ssh_runtime_settings(raw)
    except ValueError:
        return SshRuntimeSettings()


def save_ssh_runtime_settings(db: Any, settings: SshRuntimeSettings) -> None:
    """Validate and persist SshRuntimeSettings into DatabaseStore app_settings."""
    norm = validate_ssh_runtime_settings(settings)
    db.set_setting("ssh_connect_timeout", str(norm.connect_timeout))
    db.set_setting("ssh_max_retries", str(norm.max_retries))
    db.set_setting("ssh_retry_delay_sec", str(norm.retry_delay_sec))
    db.set_setting("ssh_server_alive_interval", str(norm.server_alive_interval))
