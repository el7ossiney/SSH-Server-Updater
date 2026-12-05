"""SSH alias runner using OpenSSH CLI for multi-distro updates, checks, and reboots."""

from datetime import datetime
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from ssh_updater.domain.distros import (
    build_health_snapshot_script,
    build_test_connection_script,
    build_update_script,
)
from ssh_updater.domain.models import (
    FleetCommandResult,
    ServerHealthSnapshot,
    ServerRunResult,
    ServerTarget,
)


SUDO_AUTH_FAILURE_MARKERS = (
    "incorrect password",
    "password is required",
    "a password is required",
    "authentication failure",
    "sorry, try again",
)


def scrub_secret(text: str, secret: str) -> str:
    """Replace any accidental occurrences of secret inside output text."""
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


def _classify_error(output_text: str, exit_code: int) -> str:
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


def _is_ssh_or_sudo_auth_error(output_text: str) -> bool:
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


class SshAliasRunner:
    """Runs updates, checks, health probes, and reboots over SSH aliases."""

    def __init__(
        self,
        ssh_executable: str = "ssh",
        popen_factory: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        self.ssh_executable = ssh_executable
        self._popen_factory = popen_factory
        self._proc_lock = threading.Lock()
        self._active_procs: dict[int, Any] = {}

    def _build_ssh_command(self, alias: str, remote_cmd: str) -> list[str]:
        return [
            self.ssh_executable,
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=15",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "--",
            alias,
            remote_cmd,
        ]

    @staticmethod
    def _wrap_remote_command(script_or_cmd: str, sudo_password: str, shell_wrap: bool) -> str:
        inner = f"sh -c '{script_or_cmd}'" if shell_wrap else script_or_cmd
        if sudo_password:
            return f"sudo -S -k -p '' {inner}"
        return f'if [ "$(id -u)" -eq 0 ]; then {inner}; else sudo -S -k -p \'\' {inner}; fi'

    def _spawn(self, cmd: list[str], stdin_secret: str) -> Any:
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
        }
        if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        proc = self._popen_factory(cmd, **popen_kwargs)
        if proc.stdin is not None:
            try:
                if stdin_secret:
                    proc.stdin.write(f"{stdin_secret}\n".encode("utf-8"))
                    proc.stdin.flush()
            except BrokenPipeError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
        return proc

    @staticmethod
    def _terminate_proc(proc: Any) -> None:
        try:
            proc.terminate()
        except Exception:
            try:
                if hasattr(proc, "kill"):
                    proc.kill()
            except Exception:
                pass
            return

        if hasattr(proc, "poll") and hasattr(proc, "wait"):
            try:
                if proc.poll() is None:
                    proc.wait(timeout=0.5)
            except Exception:
                try:
                    if hasattr(proc, "kill"):
                        proc.kill()
                except Exception:
                    pass

    def terminate_active(self) -> None:
        """Synchronously terminate all active child SSH processes."""
        with self._proc_lock:
            procs = list(self._active_procs.values())
        for proc in procs:
            self._terminate_proc(proc)

    def _start_cancel_watcher(self, proc: Any, cancel_event: threading.Event) -> tuple[threading.Event, threading.Thread]:
        done_event = threading.Event()

        def watch() -> None:
            while not done_event.is_set():
                if cancel_event.is_set():
                    self._terminate_proc(proc)
                    return
                done_event.wait(0.1)

        thread = threading.Thread(target=watch, daemon=True)
        thread.start()
        return done_event, thread

    def _run_process(
        self,
        cmd: list[str],
        stdin_secret: str,
        on_line: Callable[[str], None],
        cancel_event: threading.Event,
    ) -> int:
        """Spawn an SSH subprocess, stream decoded lines, and handle cancellation cleanly."""
        proc = self._spawn(cmd, stdin_secret)
        with self._proc_lock:
            self._active_procs[id(proc)] = proc
        done_event, watcher = self._start_cancel_watcher(proc, cancel_event)
        try:
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    line = (
                        raw_line.decode("utf-8", errors="replace")
                        if isinstance(raw_line, (bytes, bytearray))
                        else str(raw_line)
                    )
                    on_line(scrub_secret(line, stdin_secret))
                    if cancel_event.is_set():
                        self._terminate_proc(proc)
                        break
            return int(proc.wait())
        finally:
            with self._proc_lock:
                self._active_procs.pop(id(proc), None)
            done_event.set()
            watcher.join(timeout=0.5)

    def run_server(
        self,
        target: ServerTarget,
        on_output: Callable[[str], None],
        on_stage: Callable[[str], None],
        cancel_event: threading.Event,
        check_only: bool = False,
        autoremove: bool = False,
        security_only: bool = False,
    ) -> ServerRunResult:
        """Connect to alias, check/install updates, check reboot, and run optional health check."""
        alias = target.alias.strip()
        if not alias:
            return ServerRunResult(
                alias=alias, success=False, error_message="Empty SSH alias.", check_only=check_only
            )

        if cancel_event.is_set():
            return ServerRunResult(
                alias=alias,
                success=False,
                error_message="Operation cancelled.",
                cancelled=True,
                check_only=check_only,
            )

        if not check_only and target.pre_update_cmd.strip():
            on_stage("pre_update")
            on_output(f"\nRunning pre-update hook: {target.pre_update_cmd.strip()}\n")
            pre_ok, pre_msg = self.run_pre_update(target, on_output, cancel_event)
            if not pre_ok:
                return ServerRunResult(
                    alias=alias,
                    success=False,
                    error_message=pre_msg,
                    cancelled=cancel_event.is_set(),
                    check_only=False,
                )

        remote_script = build_update_script(
            target.distro,
            check_only=check_only,
            autoremove=bool(autoremove or target.autoremove),
            security_only=bool(security_only or target.security_only),
            exclude_packages=target.exclude_packages,
        )
        remote_cmd = self._wrap_remote_command(remote_script, target.sudo_password, shell_wrap=True)
        cmd = self._build_ssh_command(alias, remote_cmd)

        state = {
            "updates_found": 0,
            "upgraded": False,
            "was_check_only": check_only,
            "low_disk_info": None,
            "reboot_required": False,
            "capturing_packages": False,
        }
        reboot_packages: list[str] = []
        updated_packages: list[str] = []
        seen_pkgs: set[str] = set()
        captured_lines: list[str] = []

        def handle_line(line: str) -> None:
            stripped = line.rstrip("\r\n")
            if stripped.startswith("__DISTRO__:"):
                return
            if stripped.startswith("__STAGE__:"):
                state["capturing_packages"] = False
                stage_map = {
                    "UPDATE": "updating",
                    "UPGRADE": "upgrading",
                    "CHECK_REBOOT": "checking_reboot",
                }
                mapped = stage_map.get(stripped.split(":", 1)[1])
                if mapped:
                    on_stage(mapped)
                return
            if stripped.startswith("__UPDATES_COUNT__:"):
                try:
                    cnt = int(stripped.split(":", 1)[1].strip())
                    state["updates_found"] = cnt
                    state["capturing_packages"] = cnt > 0
                except ValueError:
                    pass
                return
            if stripped == "__NO_UPDATES__":
                state["capturing_packages"] = False
                state["upgraded"] = False
                return
            if stripped == "__CHECK_ONLY__":
                state["capturing_packages"] = False
                state["was_check_only"] = True
                state["upgraded"] = False
                return
            if stripped.startswith("__UPGRADED__:"):
                state["capturing_packages"] = False
                state["upgraded"] = True
                return
            if stripped.startswith("__LOW_DISK__:"):
                state["capturing_packages"] = False
                parts = stripped.split(":", 2)
                if len(parts) == 3:
                    state["low_disk_info"] = (parts[1], parts[2])
                return
            if stripped == "__REBOOT_REQUIRED__":
                state["capturing_packages"] = False
                state["reboot_required"] = True
                return
            if stripped.startswith("__REBOOT_PKG__:"):
                pkg = stripped.split(":", 1)[1].strip()
                if pkg and pkg not in seen_pkgs:
                    seen_pkgs.add(pkg)
                    reboot_packages.append(pkg)
                return
            if stripped == "__NO_REBOOT__":
                state["capturing_packages"] = False
                state["reboot_required"] = False
                return

            if state["capturing_packages"]:
                pkg_line = stripped.strip()
                if pkg_line and len(updated_packages) < 200:
                    updated_packages.append(pkg_line)

            captured_lines.append(line)
            on_output(line)

        on_stage("connecting")
        try:
            exit_code = self._run_process(cmd, target.sudo_password, handle_line, cancel_event)
        except Exception as exc:
            return ServerRunResult(
                alias=alias,
                success=False,
                error_message=f"Failed to start ssh: {exc}",
                check_only=check_only,
                packages=updated_packages,
            )

        if cancel_event.is_set():
            return ServerRunResult(
                alias=alias,
                success=False,
                updates_found=int(state["updates_found"]),
                upgraded=bool(state["upgraded"]),
                reboot_required=bool(state["reboot_required"]),
                reboot_packages=reboot_packages,
                error_message="Operation cancelled by user.",
                cancelled=True,
                check_only=bool(state["was_check_only"]),
                packages=updated_packages,
            )

        if exit_code != 0:
            low_disk = state["low_disk_info"]
            if low_disk is not None:
                mount, avail = low_disk
                error_msg = f"Low disk space on {mount} ({avail} free). Upgrade aborted to protect server."
            else:
                error_msg = _classify_error("".join(captured_lines), exit_code)
            return ServerRunResult(
                alias=alias,
                success=False,
                updates_found=int(state["updates_found"]),
                upgraded=bool(state["upgraded"]),
                reboot_required=bool(state["reboot_required"]),
                reboot_packages=reboot_packages,
                error_message=error_msg,
                check_only=bool(state["was_check_only"]),
                packages=updated_packages,
            )

        health_ok: bool | None = None
        health_message = ""
        if not state["was_check_only"] and state["upgraded"] and target.health_check_cmd.strip():
            on_stage("health_check")
            on_output(f"\nRunning health check: {target.health_check_cmd.strip()}\n")
            health_ok, health_message = self.run_health_check(target, on_output, cancel_event)
            if not health_ok:
                return ServerRunResult(
                    alias=alias,
                    success=False,
                    updates_found=int(state["updates_found"]),
                    upgraded=bool(state["upgraded"]),
                    reboot_required=bool(state["reboot_required"]),
                    reboot_packages=reboot_packages,
                    error_message=health_message,
                    cancelled=cancel_event.is_set(),
                    check_only=bool(state["was_check_only"]),
                    health_ok=False,
                    health_message=health_message,
                    packages=updated_packages,
                )

        return ServerRunResult(
            alias=alias,
            success=True,
            updates_found=int(state["updates_found"]),
            upgraded=bool(state["upgraded"]),
            reboot_required=bool(state["reboot_required"]),
            reboot_packages=reboot_packages,
            check_only=bool(state["was_check_only"]),
            health_ok=health_ok,
            health_message=health_message,
            packages=updated_packages,
        )

    def _run_hook_command(
        self,
        target: ServerTarget,
        command_text: str,
        label: str,
        on_output: Callable[[str], None],
        cancel_event: threading.Event,
    ) -> tuple[bool, str]:
        alias = target.alias.strip()
        clean_cmd = command_text.strip()
        if not clean_cmd:
            return True, ""

        cmd = self._build_ssh_command(alias, clean_cmd)
        try:
            exit_code = self._run_process(cmd, "", on_output, cancel_event)
        except Exception as exc:
            return False, f"{label} failed to start ssh: {exc}"

        if cancel_event.is_set():
            return False, f"{label} cancelled."
        if exit_code != 0:
            return False, f"{label} failed (exit code {exit_code})."
        return True, f"{label} passed."

    def run_pre_update(
        self,
        target: ServerTarget,
        on_output: Callable[[str], None],
        cancel_event: threading.Event,
    ) -> tuple[bool, str]:
        """Run a user-configured pre-update hook command before applying updates."""
        return self._run_hook_command(target, target.pre_update_cmd, "Pre-update hook", on_output, cancel_event)

    def run_health_check(
        self,
        target: ServerTarget,
        on_output: Callable[[str], None],
        cancel_event: threading.Event,
    ) -> tuple[bool, str]:
        """Run a user-configured post-update health check command on the server."""
        return self._run_hook_command(target, target.health_check_cmd, "Health check", on_output, cancel_event)

    def wait_for_reconnect(
        self,
        target: ServerTarget,
        cancel_event: threading.Event,
        timeout_sec: int = 180,
        poll_interval: int = 5,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> tuple[bool, str]:
        """Poll SSH connectivity until the rebooted server accepts connections or times out."""
        alias = target.alias.strip()
        if not alias:
            return False, "Empty SSH alias."

        probe_cmd = [
            self.ssh_executable,
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "--",
            alias,
            "true",
        ]
        timeout_total = max(1.0, float(timeout_sec))
        step = max(0.1, float(poll_interval))
        elapsed = 0.0
        deadline = time.monotonic() + timeout_total

        while elapsed < timeout_total and time.monotonic() < deadline:
            if cancel_event.is_set():
                return False, "Reconnect wait cancelled."
            try:
                exit_code = self._run_process(probe_cmd, "", lambda _s: None, cancel_event)
                if exit_code == 0:
                    return True, f"{alias} is back online."
            except Exception:
                pass
            if cancel_event.is_set():
                return False, "Reconnect wait cancelled."
            sleep_for = min(step, max(0.0, timeout_total - elapsed), max(0.0, deadline - time.monotonic()))
            if sleep_for <= 0:
                break
            sleep_fn(sleep_for)
            elapsed += sleep_for

        if cancel_event.is_set():
            return False, "Reconnect wait cancelled."
        return False, f"Timed out waiting for {alias} to reconnect."

    def reboot_server(
        self,
        target: ServerTarget,
        on_output: Callable[[str], None],
        cancel_event: threading.Event,
    ) -> tuple[bool, str]:
        """Send a reboot command to an SSH alias."""
        alias = target.alias.strip()
        if not alias:
            return False, "Empty SSH alias."

        remote_cmd = self._wrap_remote_command("reboot", target.sudo_password, shell_wrap=False)
        cmd = self._build_ssh_command(alias, remote_cmd)
        captured_lines: list[str] = []

        def handle_line(line: str) -> None:
            captured_lines.append(line)
            on_output(line)

        try:
            exit_code = self._run_process(cmd, target.sudo_password, handle_line, cancel_event)
        except Exception as exc:
            return False, f"Failed to start ssh: {exc}"

        if cancel_event.is_set():
            return False, "Reboot cancelled."

        combined = "".join(captured_lines)
        if _is_ssh_or_sudo_auth_error(combined):
            return False, _classify_error(combined, exit_code)
        if exit_code in (0, 255):
            return True, f"Reboot initiated on {alias}."
        return False, f"Reboot failed with exit code {exit_code}."

    def test_connection(
        self,
        target: ServerTarget,
        on_output: Callable[[str], None],
        cancel_event: threading.Event,
    ) -> tuple[bool, str, str]:
        """Verify SSH alias connectivity, sudo auth, OS, package manager, and disk free."""
        alias = target.alias.strip()
        if not alias:
            return False, "Empty SSH alias.", ""

        remote_cmd = self._wrap_remote_command(
            build_test_connection_script(), target.sudo_password, shell_wrap=True
        )
        cmd = self._build_ssh_command(alias, remote_cmd)
        probe = {"distro": "", "os": "", "disk": ""}
        captured_lines: list[str] = []

        def handle_line(line: str) -> None:
            stripped = line.rstrip("\r\n")
            if stripped.startswith("__DISTRO__:"):
                probe["distro"] = stripped.split(":", 1)[1].strip()
            elif stripped.startswith("__OS__:"):
                probe["os"] = stripped.split(":", 1)[1].strip()
            elif stripped.startswith("__DISK_FREE__:"):
                probe["disk"] = stripped.split(":", 1)[1].strip()
            else:
                captured_lines.append(line)
                on_output(line)

        try:
            exit_code = self._run_process(cmd, target.sudo_password, handle_line, cancel_event)
        except Exception as exc:
            return False, f"Failed to start ssh: {exc}", ""

        if cancel_event.is_set():
            return False, "Connection test cancelled.", ""
        if exit_code != 0:
            return False, _classify_error("".join(captured_lines), exit_code), ""

        os_part = probe["os"] or "Linux"
        distro_part = probe["distro"] or "unknown"
        disk_part = probe["disk"] or "?"
        return True, f"Connected — {os_part} ({distro_part}), {disk_part} free on /, sudo verified.", probe["distro"]

    def run_adhoc_command(
        self,
        target: ServerTarget,
        command: str,
        use_sudo: bool,
        on_output: Callable[[str], None],
        cancel_event: threading.Event,
    ) -> FleetCommandResult:
        """Execute an ad-hoc command on a single SSH alias with optional sudo."""
        alias = target.alias.strip()
        clean_cmd = (command or "").strip()
        if not alias:
            return FleetCommandResult(alias=alias, success=False, exit_code=1, error_message="Empty SSH alias.")
        if not clean_cmd:
            return FleetCommandResult(alias=alias, success=False, exit_code=1, error_message="Command is empty.")
        if cancel_event.is_set():
            return FleetCommandResult(
                alias=alias, success=False, exit_code=1, error_message="Operation cancelled.", cancelled=True
            )

        t0 = time.monotonic()
        if use_sudo:
            remote_cmd = self._wrap_remote_command(clean_cmd, target.sudo_password, shell_wrap=False)
            stdin_secret = target.sudo_password
        else:
            remote_cmd = clean_cmd
            stdin_secret = ""

        cmd = self._build_ssh_command(alias, remote_cmd)
        lines: list[str] = []

        def handle_line(line: str) -> None:
            clean = scrub_secret(line, target.sudo_password)
            lines.append(clean)
            on_output(clean)

        try:
            exit_code = self._run_process(cmd, stdin_secret, handle_line, cancel_event)
        except Exception as exc:
            return FleetCommandResult(
                alias=alias,
                success=False,
                exit_code=1,
                output=scrub_secret("".join(lines), target.sudo_password),
                error_message=f"Failed to start ssh: {exc}",
                duration_sec=round(time.monotonic() - t0, 2),
            )

        duration = round(time.monotonic() - t0, 2)
        output_text = scrub_secret("".join(lines), target.sudo_password)
        if cancel_event.is_set():
            return FleetCommandResult(
                alias=alias,
                success=False,
                exit_code=exit_code,
                output=output_text,
                error_message="Operation cancelled.",
                duration_sec=duration,
                cancelled=True,
            )

        if exit_code != 0:
            return FleetCommandResult(
                alias=alias,
                success=False,
                exit_code=exit_code,
                output=output_text,
                error_message=_classify_error(output_text, exit_code),
                duration_sec=duration,
            )

        return FleetCommandResult(
            alias=alias,
            success=True,
            exit_code=0,
            output=output_text,
            duration_sec=duration,
        )

    def collect_health_snapshot(
        self,
        target: ServerTarget,
        cancel_event: threading.Event,
    ) -> ServerHealthSnapshot:
        """Collect OS, kernel, uptime, disk, memory, and load snapshot without sudo."""
        alias = target.alias.strip()
        checked_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not alias:
            return ServerHealthSnapshot(
                alias=alias, success=False, error_message="Empty SSH alias.", checked_at=checked_at
            )
        if cancel_event.is_set():
            return ServerHealthSnapshot(
                alias=alias, success=False, error_message="Scan cancelled.", checked_at=checked_at
            )

        remote_cmd = f"sh -c '{build_health_snapshot_script()}'"
        cmd = self._build_ssh_command(alias, remote_cmd)
        data: dict[str, str] = {}
        captured_lines: list[str] = []

        def handle_line(line: str) -> None:
            stripped = line.rstrip("\r\n")
            if stripped.startswith("__HEALTH_") and ":" in stripped:
                key, val = stripped.split(":", 1)
                data[key] = val.strip()
            else:
                captured_lines.append(line)

        try:
            exit_code = self._run_process(cmd, "", handle_line, cancel_event)
        except Exception as exc:
            return ServerHealthSnapshot(
                alias=alias, success=False, error_message=f"Failed to start ssh: {exc}", checked_at=checked_at
            )

        if cancel_event.is_set():
            return ServerHealthSnapshot(
                alias=alias, success=False, error_message="Scan cancelled.", checked_at=checked_at
            )
        if exit_code != 0:
            return ServerHealthSnapshot(
                alias=alias,
                success=False,
                error_message=_classify_error("".join(captured_lines), exit_code),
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
            checked_at=checked_at,
        )
