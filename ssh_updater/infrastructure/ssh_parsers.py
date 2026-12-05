"""Pure output parsers, marker state tracking, and error classifiers for SSH output."""

from typing import Callable

from ssh_updater.domain.models import ServerHealthSnapshot
from ssh_updater.infrastructure.ssl_checker import (
    parse_letsencrypt_probe_entries,
    summarize_ssl_results,
)

SUDO_AUTH_FAILURE_MARKERS = (
    "incorrect password",
    "password is required",
    "a password is required",
    "authentication failure",
    "sorry, try again",
)

TRANSIENT_NETWORK_MARKERS = (
    "connection timed out",
    "connection reset by peer",
    "broken pipe",
    "temporary failure in name resolution",
    "network is unreachable",
    "no route to host",
    "kex_exchange_identification",
    "connection closed by remote host",
)

_STAGE_MAP = {
    "UPDATE": "updating",
    "UPGRADE": "upgrading",
    "CHECK_REBOOT": "checking_reboot",
}


def scrub_secret(text: str, secret: str) -> str:
    """Replace any accidental occurrences of secret inside output text."""
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


def classify_error(output_text: str, exit_code: int) -> str:
    """Map raw SSH/sudo output and exit code to a clear user-facing error message."""
    lowered = output_text.lower()
    if any(marker in lowered for marker in SUDO_AUTH_FAILURE_MARKERS):
        return "Sudo authentication failed. Check stored sudo password."
    if "could not resolve hostname" in lowered:
        return "SSH error: Could not resolve hostname for alias."
    if "connection timed out" in lowered:
        return "SSH error: Connection timed out."
    if "connection refused" in lowered:
        return "SSH error: Connection refused."
    if "permission denied" in lowered:
        return "SSH error: Permission denied (check ~/.ssh/config or SSH keys)."
    if "host key verification failed" in lowered:
        return "SSH error: Host key verification failed."
    return f"Command failed with exit code {exit_code}."


def is_ssh_or_sudo_auth_error(output_text: str) -> bool:
    """Return True if output reflects an SSH connectivity or sudo password error."""
    lowered = output_text.lower()
    return any(
        marker in lowered
        for marker in (
            *SUDO_AUTH_FAILURE_MARKERS,
            "could not resolve hostname",
            "connection timed out",
            "connection refused",
            "permission denied",
            "host key verification failed",
        )
    )


def is_transient_network_error(output_text: str, exit_code: int) -> bool:
    """Return True only for transient SSH transport errors (never auth/sudo/host-key failures)."""
    lowered = (output_text or "").lower()
    if any(
        marker in lowered
        for marker in (
            *SUDO_AUTH_FAILURE_MARKERS,
            "permission denied",
            "host key verification failed",
        )
    ):
        return False
    if any(marker in lowered for marker in TRANSIENT_NETWORK_MARKERS):
        return True
    return exit_code == 255 and not lowered.strip()


class UpdateStreamParser:
    """Stateful parser consuming streamed SSH update script markers and package lines."""

    def __init__(self, check_only: bool, on_stage: Callable[[str], None]) -> None:
        self.updates_found = 0
        self.upgraded = False
        self.was_check_only = check_only
        self.detected_distro = ""
        self.upgrade_started = False
        self.low_disk_info: tuple[str, str] | None = None
        self.reboot_required = False
        self.capturing_packages = False
        self.reboot_packages: list[str] = []
        self.updated_packages: list[str] = []
        self._seen_reboot_pkgs: set[str] = set()
        self._on_stage = on_stage

    def feed(self, line: str) -> bool:
        """Process one line; returns True if it was an internal marker (not user output)."""
        stripped = line.rstrip("\r\n")
        if stripped.startswith("__DISTRO__:"):
            self.detected_distro = stripped.split(":", 1)[1].strip()
            return True
        if stripped.startswith("__STAGE__:"):
            self.capturing_packages = False
            stage_code = stripped.split(":", 1)[1]
            if stage_code == "UPGRADE":
                self.upgrade_started = True
            mapped = _STAGE_MAP.get(stage_code)
            if mapped:
                self._on_stage(mapped)
            return True
        if stripped.startswith("__UPDATES_COUNT__:"):
            try:
                cnt = int(stripped.split(":", 1)[1].strip())
                self.updates_found = cnt
                self.capturing_packages = cnt > 0
            except ValueError:
                pass
            return True
        if stripped == "__NO_UPDATES__":
            self.capturing_packages = False
            self.upgraded = False
            return True
        if stripped == "__CHECK_ONLY__":
            self.capturing_packages = False
            self.was_check_only = True
            self.upgraded = False
            return True
        if stripped.startswith("__UPGRADED__:"):
            self.capturing_packages = False
            self.upgrade_started = True
            self.upgraded = True
            return True
        if stripped.startswith("__LOW_DISK__:"):
            self.capturing_packages = False
            parts = stripped.split(":", 2)
            if len(parts) == 3:
                self.low_disk_info = (parts[1], parts[2])
            return True
        if stripped == "__REBOOT_REQUIRED__":
            self.capturing_packages = False
            self.reboot_required = True
            return True
        if stripped.startswith("__REBOOT_PKG__:"):
            pkg = stripped.split(":", 1)[1].strip()
            if pkg and pkg not in self._seen_reboot_pkgs:
                self._seen_reboot_pkgs.add(pkg)
                self.reboot_packages.append(pkg)
            return True
        if stripped == "__NO_REBOOT__":
            self.capturing_packages = False
            self.reboot_required = False
            return True

        if self.capturing_packages:
            pkg_line = stripped.strip()
            if pkg_line and len(self.updated_packages) < 200:
                self.updated_packages.append(pkg_line)
        return False


def parse_health_snapshot_output(
    alias: str,
    data: dict[str, str],
    captured_output: str,
    exit_code: int,
    checked_at: str,
    cancelled: bool = False,
    ssl_entries: list[str] | None = None,
) -> ServerHealthSnapshot:
    """Build a ServerHealthSnapshot from parsed health markers and process exit status."""
    if cancelled:
        return ServerHealthSnapshot(
            alias=alias, success=False, error_message="Scan cancelled.", checked_at=checked_at
        )
    if exit_code != 0:
        return ServerHealthSnapshot(
            alias=alias,
            success=False,
            error_message=classify_error(captured_output, exit_code),
            checked_at=checked_at,
        )

    try:
        disk_pct = int(data.get("__HEALTH_DISK_PCT__", "-1"))
    except ValueError:
        disk_pct = -1
    try:
        mem_pct = int(data.get("__HEALTH_MEM_PCT__", "-1"))
    except ValueError:
        mem_pct = -1

    ssl_results = parse_letsencrypt_probe_entries(ssl_entries or [])
    ssl_min_days, ssl_summary = summarize_ssl_results(ssl_results)

    return ServerHealthSnapshot(
        alias=alias,
        success=True,
        os_name=data.get("__HEALTH_OS__", "Linux"),
        kernel=data.get("__HEALTH_KERNEL__", ""),
        uptime=data.get("__HEALTH_UPTIME__", ""),
        disk_used_pct=disk_pct,
        disk_free=data.get("__HEALTH_DISK_FREE__", ""),
        mem_used_pct=mem_pct,
        mem_summary=data.get("__HEALTH_MEM_SUM__", ""),
        load_avg=data.get("__HEALTH_LOAD__", ""),
        ssl_min_days=ssl_min_days,
        ssl_summary=ssl_summary,
        checked_at=checked_at,
    )
