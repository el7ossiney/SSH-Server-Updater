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
from ssh_updater.infrastructure.ssh_parsers import (
    UpdateStreamParser,
    classify_error,
    is_ssh_or_sudo_auth_error,
    parse_health_snapshot_output,
    scrub_secret,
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

        parser = UpdateStreamParser(check_only=check_only, on_stage=on_stage)
        captured_lines: list[str] = []

        def handle_line(line: str) -> None:
            if parser.feed(line):
                return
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
                packages=parser.updated_packages,
            )

        if cancel_event.is_set():
            return ServerRunResult(
                alias=alias,
                success=False,
                updates_found=parser.updates_found,
                upgraded=parser.upgraded,
                reboot_required=parser.reboot_required,
                reboot_packages=parser.reboot_packages,
                error_message="Operation cancelled by user.",
                cancelled=True,
                check_only=parser.was_check_only,
                packages=parser.updated_packages,
            )

        if exit_code != 0:
            low_disk = parser.low_disk_info
            if low_disk is not None:
                mount, avail = low_disk
                error_msg = f"Low disk space on {mount} ({avail} free). Upgrade aborted to protect server."
            else:
                error_msg = classify_error("".join(captured_lines), exit_code)
            return ServerRunResult(
                alias=alias,
                success=False,
                updates_found=parser.updates_found,
                upgraded=parser.upgraded,
                reboot_required=parser.reboot_required,
                reboot_packages=parser.reboot_packages,
                error_message=error_msg,
                check_only=parser.was_check_only,
                packages=parser.updated_packages,
            )

        health_ok: bool | None = None
        health_message = ""
        if not parser.was_check_only and parser.upgraded and target.health_check_cmd.strip():
            on_stage("health_check")
            on_output(f"\nRunning health check: {target.health_check_cmd.strip()}\n")
            health_ok, health_message = self.run_health_check(target, on_output, cancel_event)
            if not health_ok:
                return ServerRunResult(
                    alias=alias,
                    success=False,
                    updates_found=parser.updates_found,
                    upgraded=parser.upgraded,
                    reboot_required=parser.reboot_required,
                    reboot_packages=parser.reboot_packages,
                    error_message=health_message,
                    cancelled=cancel_event.is_set(),
                    check_only=parser.was_check_only,
                    health_ok=False,
                    health_message=health_message,
                    packages=parser.updated_packages,
                )

        return ServerRunResult(
            alias=alias,
            success=True,
            updates_found=parser.updates_found,
            upgraded=parser.upgraded,
            reboot_required=parser.reboot_required,
            reboot_packages=parser.reboot_packages,
            check_only=parser.was_check_only,
            health_ok=health_ok,
            health_message=health_message,
            packages=parser.updated_packages,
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
        if is_ssh_or_sudo_auth_error(combined):
            return False, classify_error(combined, exit_code)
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
            return False, classify_error("".join(captured_lines), exit_code), ""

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
                error_message=classify_error(output_text, exit_code),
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

        return parse_health_snapshot_output(
            alias=alias,
            data=data,
            captured_output="".join(captured_lines),
            exit_code=exit_code,
            checked_at=checked_at,
            cancelled=cancel_event.is_set(),
        )
