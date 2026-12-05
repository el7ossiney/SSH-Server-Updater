"""SSH alias runner using Windows OpenSSH CLI for multi-distro updates and reboot."""

import subprocess
import sys
import threading
from typing import Any, Callable

from distros import build_test_connection_script, build_update_script
from models import ServerRunResult, ServerTarget

SUDO_AUTH_FAILURE_MARKERS = (
    "incorrect password",
    "password is required",
    "a password is required",
    "authentication failure",
    "sorry, try again",
)


def _classify_error(output_text: str, exit_code: int) -> str:
    lowered = output_text.lower()
    if any(marker in lowered for marker in SUDO_AUTH_FAILURE_MARKERS):
        return "Sudo authentication failed. Check SUDO_PASSWORD in .env."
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
    """Runs updates on SSH aliases configured in ~/.ssh/config via OpenSSH."""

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

    def _spawn(self, cmd: list[str], sudo_password: str) -> Any:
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
                if sudo_password:
                    proc.stdin.write(f"{sudo_password}\n".encode("utf-8"))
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

    def run_server(
        self,
        target: ServerTarget,
        on_output: Callable[[str], None],
        on_stage: Callable[[str], None],
        cancel_event: threading.Event,
        check_only: bool = False,
        autoremove: bool = False,
    ) -> ServerRunResult:
        """Connect to alias, check/install updates, and check reboot status."""
        alias = target.alias.strip()
        if not alias:
            return ServerRunResult(alias=alias, success=False, error_message="Empty SSH alias.", check_only=check_only)

        if cancel_event.is_set():
            return ServerRunResult(
                alias=alias,
                success=False,
                error_message="Operation cancelled.",
                cancelled=True,
                check_only=check_only,
            )

        effective_autoremove = bool(autoremove or target.autoremove)
        remote_script = build_update_script(
            target.distro,
            check_only=check_only,
            autoremove=effective_autoremove,
        )
        remote_cmd = self._wrap_remote_command(
            remote_script,
            target.sudo_password,
            shell_wrap=True,
        )
        cmd = self._build_ssh_command(alias, remote_cmd)

        updates_found = 0
        upgraded = False
        was_check_only = check_only
        low_disk_info: tuple[str, str] | None = None
        reboot_required = False
        reboot_packages: list[str] = []
        seen_pkgs: set[str] = set()
        captured_lines: list[str] = []

        on_stage("connecting")
        try:
            proc = self._spawn(cmd, target.sudo_password)
        except Exception as exc:
            return ServerRunResult(
                alias=alias,
                success=False,
                error_message=f"Failed to start ssh: {exc}",
                check_only=check_only,
            )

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
                    stripped = line.rstrip("\r\n")

                    if stripped.startswith("__DISTRO__:"):
                        continue
                    if stripped.startswith("__STAGE__:"):
                        stage = stripped.split(":", 1)[1]
                        if stage == "UPDATE":
                            on_stage("updating")
                        elif stage == "UPGRADE":
                            on_stage("upgrading")
                        elif stage == "CHECK_REBOOT":
                            on_stage("checking_reboot")
                    elif stripped.startswith("__UPDATES_COUNT__:"):
                        try:
                            updates_found = int(stripped.split(":", 1)[1].strip())
                        except ValueError:
                            pass
                    elif stripped == "__NO_UPDATES__":
                        upgraded = False
                    elif stripped == "__CHECK_ONLY__":
                        was_check_only = True
                        upgraded = False
                    elif stripped.startswith("__UPGRADED__:"):
                        upgraded = True
                    elif stripped.startswith("__LOW_DISK__:"):
                        parts = stripped.split(":", 2)
                        if len(parts) == 3:
                            low_disk_info = (parts[1], parts[2])
                    elif stripped == "__REBOOT_REQUIRED__":
                        reboot_required = True
                    elif stripped.startswith("__REBOOT_PKG__:"):
                        pkg = stripped.split(":", 1)[1].strip()
                        if pkg and pkg not in seen_pkgs:
                            seen_pkgs.add(pkg)
                            reboot_packages.append(pkg)
                    elif stripped == "__NO_REBOOT__":
                        reboot_required = False
                    else:
                        if target.sudo_password and target.sudo_password in line:
                            line = line.replace(target.sudo_password, "***")
                        captured_lines.append(line)
                        on_output(line)

                    if cancel_event.is_set():
                        self._terminate_proc(proc)
                        break

            exit_code = proc.wait()
        finally:
            with self._proc_lock:
                self._active_procs.pop(id(proc), None)
            done_event.set()
            watcher.join(timeout=0.5)

        if cancel_event.is_set():
            return ServerRunResult(
                alias=alias,
                success=False,
                updates_found=updates_found,
                upgraded=upgraded,
                reboot_required=reboot_required,
                reboot_packages=reboot_packages,
                error_message="Operation cancelled by user.",
                cancelled=True,
                check_only=was_check_only,
            )

        if exit_code != 0:
            if low_disk_info is not None:
                mount, avail = low_disk_info
                error_msg = f"Low disk space on {mount} ({avail} free). Upgrade aborted to protect server."
            else:
                error_msg = _classify_error("".join(captured_lines), exit_code)
            return ServerRunResult(
                alias=alias,
                success=False,
                updates_found=updates_found,
                upgraded=upgraded,
                reboot_required=reboot_required,
                reboot_packages=reboot_packages,
                error_message=error_msg,
                check_only=was_check_only,
            )

        return ServerRunResult(
            alias=alias,
            success=True,
            updates_found=updates_found,
            upgraded=upgraded,
            reboot_required=reboot_required,
            reboot_packages=reboot_packages,
            check_only=was_check_only,
        )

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

        try:
            proc = self._spawn(cmd, target.sudo_password)
        except Exception as exc:
            return False, f"Failed to start ssh: {exc}"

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
                    if target.sudo_password and target.sudo_password in line:
                        line = line.replace(target.sudo_password, "***")
                    captured_lines.append(line)
                    on_output(line)
                    if cancel_event.is_set():
                        self._terminate_proc(proc)
                        break
            exit_code = proc.wait()
        finally:
            with self._proc_lock:
                self._active_procs.pop(id(proc), None)
            done_event.set()
            watcher.join(timeout=0.5)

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
            build_test_connection_script(),
            target.sudo_password,
            shell_wrap=True,
        )
        cmd = self._build_ssh_command(alias, remote_cmd)
        detected_distro = ""
        os_name = ""
        disk_free = ""
        captured_lines: list[str] = []

        try:
            proc = self._spawn(cmd, target.sudo_password)
        except Exception as exc:
            return False, f"Failed to start ssh: {exc}", ""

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
                    stripped = line.rstrip("\r\n")
                    if stripped.startswith("__DISTRO__:"):
                        detected_distro = stripped.split(":", 1)[1].strip()
                    elif stripped.startswith("__OS__:"):
                        os_name = stripped.split(":", 1)[1].strip()
                    elif stripped.startswith("__DISK_FREE__:"):
                        disk_free = stripped.split(":", 1)[1].strip()
                    else:
                        if target.sudo_password and target.sudo_password in line:
                            line = line.replace(target.sudo_password, "***")
                        captured_lines.append(line)
                        on_output(line)

                    if cancel_event.is_set():
                        self._terminate_proc(proc)
                        break

            exit_code = proc.wait()
        finally:
            with self._proc_lock:
                self._active_procs.pop(id(proc), None)
            done_event.set()
            watcher.join(timeout=0.5)

        if cancel_event.is_set():
            return False, "Connection test cancelled.", ""

        if exit_code != 0:
            return False, _classify_error("".join(captured_lines), exit_code), ""

        os_part = os_name or "Linux"
        distro_part = detected_distro or "unknown"
        disk_part = disk_free or "?"
        return True, f"Connected — {os_part} ({distro_part}), {disk_part} free on /, sudo verified.", detected_distro
