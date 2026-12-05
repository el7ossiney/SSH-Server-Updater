"""OpenSSH SCP file push (parallel) and pull runner with strict path/alias validation."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from ssh_updater.domain.models import ServerTarget
from ssh_updater.infrastructure.ssh_parsers import classify_error
from ssh_updater.infrastructure.terminal_launcher import validate_ssh_alias

_FORBIDDEN_REMOTE_CHARS = set(";|&`$()'\n\r\0\"\t<>{}*?\\")


@dataclass
class ScpTransferResult:
    """Outcome of one SCP file push or pull operation."""

    alias: str
    direction: str
    local_path: str
    remote_path: str
    success: bool
    error_message: str = ""
    duration_sec: float = 0.0
    cancelled: bool = False


def validate_remote_path(path: str) -> str:
    """Validate a remote filesystem path before passing it to OpenSSH scp."""
    clean = (path or "").strip()
    if not clean:
        raise ValueError("Remote path is required.")
    if clean.startswith("-"):
        raise ValueError("Remote path cannot start with '-'.")
    if any(ch in _FORBIDDEN_REMOTE_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        raise ValueError("Remote path contains disallowed shell characters.")
    return clean


class ScpTransferRunner:
    """Runs non-interactive OpenSSH `scp` push/pull transfers with cancellation support."""

    def __init__(
        self,
        scp_executable: str = "scp",
        popen_factory: Callable[..., Any] = subprocess.Popen,
        connect_timeout: int = 15,
    ) -> None:
        self.scp_executable = scp_executable
        self._popen_factory = popen_factory
        self.connect_timeout = max(5, min(int(connect_timeout), 60))

    def build_scp_command(
        self,
        alias: str,
        local_path: Path,
        remote_path: str,
        direction: str,
    ) -> list[str]:
        """Build argv command for `scp -B` push or pull."""
        clean_alias = validate_ssh_alias(alias)
        clean_remote = validate_remote_path(remote_path)
        remote_spec = f"{clean_alias}:{clean_remote}"
        local_obj = Path(local_path)
        local_str = str(local_obj)
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in local_str):
            raise ValueError("Local path contains disallowed control characters.")
        if not local_obj.is_absolute() and ":" in local_str:
            local_str = f"./{local_str}"

        if direction == "push":
            src, dst = local_str, remote_spec
        elif direction == "pull":
            src, dst = remote_spec, local_str
        else:
            raise ValueError(f"Unsupported transfer direction: '{direction}'.")

        return [
            self.scp_executable,
            "-B",
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={self.connect_timeout}",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "--",
            src,
            dst,
        ]

    def _run_scp(
        self,
        cmd: list[str],
        cancel_event: threading.Event,
    ) -> tuple[int, str]:
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
        }
        if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        proc = self._popen_factory(cmd, **kwargs)
        done_ev = threading.Event()

        def watch() -> None:
            while not done_ev.is_set():
                if cancel_event.is_set():
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    return
                done_ev.wait(0.1)

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        captured: list[str] = []
        try:
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    line = (
                        raw_line.decode("utf-8", errors="replace")
                        if isinstance(raw_line, (bytes, bytearray))
                        else str(raw_line)
                    )
                    captured.append(line)
                    if cancel_event.is_set():
                        break
            exit_code = int(proc.wait())
        finally:
            done_ev.set()
            watcher.join(timeout=0.5)
        return exit_code, "".join(captured)

    def push_file(
        self,
        target: ServerTarget,
        local_path: Path,
        remote_path: str,
        cancel_event: threading.Event,
    ) -> ScpTransferResult:
        """Push a local file to a remote server path via scp."""
        alias = target.alias.strip()
        src = Path(local_path)
        if not src.is_file():
            return ScpTransferResult(
                alias=alias,
                direction="push",
                local_path=str(src),
                remote_path=remote_path,
                success=False,
                error_message=f"Local file not found: {src}",
            )
        if cancel_event.is_set():
            return ScpTransferResult(
                alias=alias,
                direction="push",
                local_path=str(src),
                remote_path=remote_path,
                success=False,
                error_message="Transfer cancelled.",
                cancelled=True,
            )

        try:
            cmd = self.build_scp_command(alias, src, remote_path, direction="push")
        except ValueError as exc:
            return ScpTransferResult(
                alias=alias,
                direction="push",
                local_path=str(src),
                remote_path=remote_path,
                success=False,
                error_message=str(exc),
            )

        t0 = time.monotonic()
        try:
            exit_code, output = self._run_scp(cmd, cancel_event)
        except Exception as exc:
            return ScpTransferResult(
                alias=alias,
                direction="push",
                local_path=str(src),
                remote_path=remote_path,
                success=False,
                error_message=f"Failed to start scp: {exc}",
                duration_sec=round(time.monotonic() - t0, 2),
            )

        dur = round(time.monotonic() - t0, 2)
        if cancel_event.is_set():
            return ScpTransferResult(
                alias=alias,
                direction="push",
                local_path=str(src),
                remote_path=remote_path,
                success=False,
                error_message="Transfer cancelled.",
                duration_sec=dur,
                cancelled=True,
            )
        if exit_code != 0:
            err = output.strip() or classify_error(output, exit_code)
            return ScpTransferResult(
                alias=alias,
                direction="push",
                local_path=str(src),
                remote_path=remote_path,
                success=False,
                error_message=err,
                duration_sec=dur,
            )
        return ScpTransferResult(
            alias=alias,
            direction="push",
            local_path=str(src),
            remote_path=remote_path,
            success=True,
            duration_sec=dur,
        )

    def pull_file(
        self,
        target: ServerTarget,
        remote_path: str,
        local_path: Path,
        cancel_event: threading.Event,
    ) -> ScpTransferResult:
        """Pull a remote file to a local destination path via scp."""
        alias = target.alias.strip()
        dst = Path(local_path)
        if cancel_event.is_set():
            return ScpTransferResult(
                alias=alias,
                direction="pull",
                local_path=str(dst),
                remote_path=remote_path,
                success=False,
                error_message="Transfer cancelled.",
                cancelled=True,
            )
        try:
            cmd = self.build_scp_command(alias, dst, remote_path, direction="pull")
        except ValueError as exc:
            return ScpTransferResult(
                alias=alias,
                direction="pull",
                local_path=str(dst),
                remote_path=remote_path,
                success=False,
                error_message=str(exc),
            )

        dst.parent.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        try:
            exit_code, output = self._run_scp(cmd, cancel_event)
        except Exception as exc:
            return ScpTransferResult(
                alias=alias,
                direction="pull",
                local_path=str(dst),
                remote_path=remote_path,
                success=False,
                error_message=f"Failed to start scp: {exc}",
                duration_sec=round(time.monotonic() - t0, 2),
            )

        dur = round(time.monotonic() - t0, 2)
        if cancel_event.is_set():
            return ScpTransferResult(
                alias=alias,
                direction="pull",
                local_path=str(dst),
                remote_path=remote_path,
                success=False,
                error_message="Transfer cancelled.",
                duration_sec=dur,
                cancelled=True,
            )
        if exit_code != 0:
            err = output.strip() or classify_error(output, exit_code)
            return ScpTransferResult(
                alias=alias,
                direction="pull",
                local_path=str(dst),
                remote_path=remote_path,
                success=False,
                error_message=err,
                duration_sec=dur,
            )
        return ScpTransferResult(
            alias=alias,
            direction="pull",
            local_path=str(dst),
            remote_path=remote_path,
            success=True,
            duration_sec=dur,
        )

    def push_file_batch(
        self,
        targets: list[ServerTarget],
        local_path: Path,
        remote_path: str,
        workers: int,
        cancel_event: threading.Event | None = None,
        on_server_done: Callable[[ScpTransferResult], None] | None = None,
    ) -> list[ScpTransferResult]:
        """Push a local file to multiple servers in parallel."""
        if not targets:
            return []
        cancel_ev = cancel_event or threading.Event()
        effective_workers = 1 if len(targets) <= 1 else max(1, min(int(workers), len(targets)))
        results: list[ScpTransferResult] = []
        lock = threading.Lock()

        def worker(target: ServerTarget) -> None:
            res = self.push_file(target, local_path, remote_path, cancel_ev)
            with lock:
                results.append(res)
            if on_server_done is not None:
                on_server_done(res)

        with ThreadPoolExecutor(max_workers=effective_workers) as pool:
            futures = [pool.submit(worker, t) for t in targets]
            for fut in as_completed(futures):
                fut.result()
        return results
