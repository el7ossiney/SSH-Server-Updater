"""Shared parallel batch execution and SQLite run-logging orchestrator."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import threading
import time
from typing import Callable

from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.domain.models import RunLogEntry, ServerRunResult, ServerTarget
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner, scrub_secret


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def resolve_run_status(result: ServerRunResult, check_only: bool) -> str:
    """Map a ServerRunResult to a canonical SQLite status string."""
    if result.cancelled:
        return "cancelled"
    if not result.success:
        return "error"
    if check_only:
        return "updates_available" if result.updates_found > 0 else "up_to_date"
    if result.upgraded:
        return "upgraded"
    return "up_to_date"


def run_batch(
    targets: list[ServerTarget],
    db: DatabaseStore,
    runner: SshAliasRunner,
    workers: int,
    check_only: bool = False,
    security_only: bool = False,
    cancel_event: threading.Event | None = None,
    on_server_start: Callable[[int, int, ServerTarget], None] | None = None,
    on_output: Callable[[ServerTarget, str], None] | None = None,
    on_stage: Callable[[int, str, int, str], None] | None = None,
    on_server_done: Callable[[ServerRunResult, str, str], None] | None = None,
) -> list[ServerRunResult]:
    """Execute a batch of server updates/checks in parallel and persist run logs."""
    if not targets:
        return []

    total = len(targets)
    effective_workers = 1 if total <= 1 else max(1, min(int(workers), total))
    batch_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    cancel_ev = cancel_event or threading.Event()
    results: list[ServerRunResult] = []
    results_lock = threading.Lock()

    def run_one(idx: int, target: ServerTarget) -> None:
        if cancel_ev.is_set():
            return

        started_at = _now_str()
        t0 = time.monotonic()
        server_lines: list[str] = []

        if on_server_start is not None:
            on_server_start(idx, total, target)

        def handle_output(line: str) -> None:
            clean_line = scrub_secret(line, target.sudo_password)
            server_lines.append(clean_line)
            if on_output is not None:
                on_output(target, clean_line)

        def handle_stage(stage: str) -> None:
            if on_stage is not None:
                on_stage(idx, target.alias, total, stage)

        result = runner.run_server(
            target=target,
            on_output=handle_output,
            on_stage=handle_stage,
            cancel_event=cancel_ev,
            check_only=check_only,
            autoremove=target.autoremove,
            security_only=bool(security_only or target.security_only),
        )

        finished_at = _now_str()
        duration_sec = round(time.monotonic() - t0, 2)
        db_status = resolve_run_status(result, check_only)

        db.record_run(
            RunLogEntry(
                alias=target.alias,
                action="check" if check_only else "update",
                batch_id=batch_id,
                started_at=started_at,
                finished_at=finished_at,
                duration_sec=duration_sec,
                status=db_status,
                success=result.success,
                updates_found=result.updates_found,
                upgraded=result.upgraded,
                reboot_required=result.reboot_required,
                reboot_packages=list(result.reboot_packages),
                error_message=scrub_secret(result.error_message, target.sudo_password),
                output_log=scrub_secret("".join(server_lines), target.sudo_password),
            )
        )
        db.update_server_last_run(
            alias=target.alias,
            status=db_status,
            updates_found=result.updates_found,
            reboot_required=result.reboot_required,
            reboot_packages=list(result.reboot_packages),
            finished_at=finished_at,
        )

        with results_lock:
            results.append(result)
        if on_server_done is not None:
            on_server_done(result, db_status, finished_at)

    with ThreadPoolExecutor(max_workers=effective_workers) as pool:
        futures = [pool.submit(run_one, idx, target) for idx, target in enumerate(targets)]
        for fut in as_completed(futures):
            fut.result()

    return results
