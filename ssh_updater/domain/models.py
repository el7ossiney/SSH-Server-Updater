"""Data models for SSH Server Updater."""

from dataclasses import dataclass, field


@dataclass
class ServerTarget:
    """Target SSH alias and runtime sudo password."""

    alias: str
    sudo_password: str = ""
    id: int | None = None
    distro: str = "auto"
    group_name: str = "General"
    autoremove: bool = False
    security_only: bool = False
    health_check_cmd: str = ""
    pre_update_cmd: str = ""
    exclude_packages: list[str] = field(default_factory=list)
    tls_endpoints: list[str] = field(default_factory=list)
    enabled: bool = True
    notes: str = ""
    last_run_at: str = ""
    last_status: str = ""
    last_updates: int = 0
    last_reboot_required: bool = False
    last_reboot_packages: list[str] = field(default_factory=list)


@dataclass
class ServerRunResult:
    """Outcome of running apt update + conditional upgrade + reboot check on one server."""

    alias: str
    success: bool
    updates_found: int = 0
    upgraded: bool = False
    reboot_required: bool = False
    reboot_packages: list[str] = field(default_factory=list)
    error_message: str = ""
    cancelled: bool = False
    check_only: bool = False
    health_ok: bool | None = None
    health_message: str = ""
    packages: list[str] = field(default_factory=list)
    distro: str = ""


@dataclass
class RunLogEntry:
    """Persisted SQLite audit log record for one server update or reboot run."""

    alias: str
    action: str
    batch_id: str
    started_at: str
    finished_at: str
    duration_sec: float
    status: str
    success: bool
    updates_found: int = 0
    upgraded: bool = False
    reboot_required: bool = False
    reboot_packages: list[str] = field(default_factory=list)
    error_message: str = ""
    output_log: str = ""
    packages: list[str] = field(default_factory=list)
    distro: str = ""
    id: int | None = None


@dataclass
class CommandSnippet:
    """Saved ad-hoc command template for Fleet Console."""

    name: str
    command: str
    use_sudo: bool = False
    id: int | None = None


@dataclass
class FleetCommandResult:
    """Outcome of running an ad-hoc SSH command on one server."""

    alias: str
    success: bool
    exit_code: int
    output: str = ""
    error_message: str = ""
    duration_sec: float = 0.0
    cancelled: bool = False


@dataclass
class ServerHealthSnapshot:
    """Point-in-time OS, disk, memory, uptime, and load snapshot for one server."""

    alias: str
    success: bool
    os_name: str = ""
    kernel: str = ""
    uptime: str = ""
    disk_used_pct: int = -1
    disk_free: str = ""
    mem_used_pct: int = -1
    mem_summary: str = ""
    load_avg: str = ""
    ssl_min_days: int | None = None
    ssl_summary: str = ""
    error_message: str = ""
    checked_at: str = ""
