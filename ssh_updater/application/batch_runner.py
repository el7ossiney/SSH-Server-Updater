"""Shared parallel batch execution, canary/stop-on-error, rolling reboot, and SQLite run-logging orchestrator."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import threading
import time
from typing import Callable

from ssh_updater.domain.models import (
    FleetCommandResult,
    RunLogEntry,
    ServerHealthSnapshot,
    ServerRunResult,
    ServerTarget,
)
from ssh_updater.domain.security_audit import ServerSecurityAudit
from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner, scrub_secret
from ssh_updater.infrastructure.ssl_checker import (
    SslCertResult,
    check_tls_endpoint,
    summarize_ssl_results,
)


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
    stop_on_error: bool = False,
    canary: bool = False,
    cancel_event: threading.Event | None = None,
    on_server_start: Callable[[int, int, ServerTarget], None] | None = None,
    on_output: Callable[[ServerTarget, str], None] | None = None,
    on_stage: Callable[[int, str, int, str], None] | None = None,
    on_server_done: Callable[[ServerRunResult, str, str], None] | None = None,
) -> list[ServerRunResult]:
    """Execute server checks/updates with optional canary stage and stop-on-error safety."""
    if not targets:
        return []

    total = len(targets)
    batch_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    cancel_ev = cancel_event or threading.Event()
    abort_ev = threading.Event()
    results: list[ServerRunResult] = []
    results_lock = threading.Lock()

    def run_one(idx: int, target: ServerTarget) -> ServerRunResult | None:
        if cancel_ev.is_set() or abort_ev.is_set():
            return None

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
                packages=list(result.packages),
                distro=result.distro or target.distro,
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
        if stop_on_error and not result.success and not result.cancelled:
            abort_ev.set()
        if on_server_done is not None:
            on_server_done(result, db_status, finished_at)
        return result

    remaining_start = 0
    if canary and total > 1:
        canary_res = run_one(0, targets[0])
        if canary_res is None or not canary_res.success or cancel_ev.is_set():
            if on_output is not None and not cancel_ev.is_set():
                on_output(
                    targets[0],
                    f"\n[CANARY] Halting remaining {total - 1} server(s) because canary '{targets[0].alias}' failed.\n",
                )
            return results
        remaining_start = 1

    remaining = targets[remaining_start:]
    if remaining:
        effective_workers = 1 if len(remaining) <= 1 else max(1, min(int(workers), len(remaining)))
        with ThreadPoolExecutor(max_workers=effective_workers) as pool:
            futures = [
                pool.submit(run_one, idx, target)
                for idx, target in enumerate(remaining, start=remaining_start)
            ]
            for fut in as_completed(futures):
                fut.result()

    return results


def run_rolling_reboot(
    targets: list[ServerTarget],
    db: DatabaseStore,
    runner: SshAliasRunner,
    cancel_event: threading.Event | None = None,
    wait_reconnect: bool = True,
    timeout_sec: int = 180,
    poll_interval: int = 5,
    on_server_start: Callable[[int, int, ServerTarget], None] | None = None,
    on_output: Callable[[ServerTarget, str], None] | None = None,
    on_server_done: Callable[[str, bool, str, str], None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[tuple[str, bool, str]]:
    """Sequentially reboot targets one at a time, waiting for SSH reconnect between nodes."""
    if not targets:
        return []

    total = len(targets)
    batch_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    cancel_ev = cancel_event or threading.Event()
    outcomes: list[tuple[str, bool, str]] = []

    for idx, target in enumerate(targets):
        if cancel_ev.is_set():
            break

        started_at = _now_str()
        t0 = time.monotonic()
        lines: list[str] = []

        if on_server_start is not None:
            on_server_start(idx, total, target)

        def handle_output(line: str) -> None:
            clean = scrub_secret(line, target.sudo_password)
            lines.append(clean)
            if on_output is not None:
                on_output(target, clean)

        ok, msg = runner.reboot_server(
            target=target,
            on_output=handle_output,
            cancel_event=cancel_ev,
        )

        if ok and wait_reconnect and not cancel_ev.is_set():
            handle_output(f"\nWaiting for {target.alias} to come back online...\n")
            re_ok, re_msg = runner.wait_for_reconnect(
                target=target,
                cancel_event=cancel_ev,
                timeout_sec=timeout_sec,
                poll_interval=poll_interval,
                sleep_fn=sleep_fn,
            )
            if re_ok:
                msg = f"{msg} ({re_msg})"
                handle_output(f"[{target.alias}] {re_msg}\n")
            else:
                ok = False
                msg = re_msg
                handle_output(f"[{target.alias}] ERROR: {re_msg}\n")

        finished_at = _now_str()
        duration_sec = round(time.monotonic() - t0, 2)
        status = "reboot_initiated" if ok else "reboot_failed"

        db.record_run(
            RunLogEntry(
                alias=target.alias,
                action="reboot",
                batch_id=batch_id,
                started_at=started_at,
                finished_at=finished_at,
                duration_sec=duration_sec,
                status=status,
                success=ok,
                error_message="" if ok else scrub_secret(msg, target.sudo_password),
                output_log=scrub_secret("".join(lines), target.sudo_password),
            )
        )
        if ok:
            db.update_server_last_run(
                alias=target.alias,
                status=status,
                updates_found=target.last_updates,
                reboot_required=False,
                reboot_packages=[],
                finished_at=finished_at,
            )

        outcomes.append((target.alias, ok, msg))
        if on_server_done is not None:
            on_server_done(target.alias, ok, msg, finished_at)

        if not ok or cancel_ev.is_set():
            if not ok and idx + 1 < total and on_output is not None:
                on_output(
                    target,
                    f"\n[ROLLING REBOOT] Halted after failure on '{target.alias}'.\n",
                )
            break

    return outcomes


def run_fleet_command(
    targets: list[ServerTarget],
    runner: SshAliasRunner,
    command: str,
    workers: int,
    use_sudo: bool = False,
    cancel_event: threading.Event | None = None,
    on_server_start: Callable[[int, int, ServerTarget], None] | None = None,
    on_output: Callable[[ServerTarget, str], None] | None = None,
    on_server_done: Callable[[FleetCommandResult], None] | None = None,
) -> list[FleetCommandResult]:
    """Run an ad-hoc SSH command in parallel across target servers."""
    if not targets:
        return []

    total = len(targets)
    effective_workers = 1 if total <= 1 else max(1, min(int(workers), total))
    cancel_ev = cancel_event or threading.Event()
    results: list[FleetCommandResult] = []
    lock = threading.Lock()

    def exec_one(idx: int, target: ServerTarget) -> None:
        if cancel_ev.is_set():
            return
        if on_server_start is not None:
            on_server_start(idx, total, target)

        def handle_line(line: str) -> None:
            if on_output is not None:
                on_output(target, line)

        res = runner.run_adhoc_command(
            target=target,
            command=command,
            use_sudo=use_sudo,
            on_output=handle_line,
            cancel_event=cancel_ev,
        )
        with lock:
            results.append(res)
        if on_server_done is not None:
            on_server_done(res)

    with ThreadPoolExecutor(max_workers=effective_workers) as pool:
        futures = [pool.submit(exec_one, idx, target) for idx, target in enumerate(targets)]
        for fut in as_completed(futures):
            fut.result()

    return results


def run_health_sweep(
    targets: list[ServerTarget],
    runner: SshAliasRunner,
    workers: int,
    cancel_event: threading.Event | None = None,
    on_server_done: Callable[[ServerHealthSnapshot], None] | None = None,
    ssl_checker_fn: Callable[[str], SslCertResult] = check_tls_endpoint,
    db: DatabaseStore | None = None,
) -> list[ServerHealthSnapshot]:
    """Collect ServerHealthSnapshot in parallel across target servers."""
    if not targets:
        return []

    effective_workers = 1 if len(targets) <= 1 else max(1, min(int(workers), len(targets)))
    cancel_ev = cancel_event or threading.Event()
    snapshots: list[ServerHealthSnapshot] = []
    lock = threading.Lock()

    def scan_one(target: ServerTarget) -> None:
        if cancel_ev.is_set():
            return
        snap = runner.collect_health_snapshot(target=target, cancel_event=cancel_ev)
        if target.tls_endpoints and not cancel_ev.is_set():
            tls_results = [ssl_checker_fn(ep) for ep in target.tls_endpoints]
            tls_days, tls_summary = summarize_ssl_results(tls_results)
            if tls_summary:
                if snap.ssl_min_days is None or (tls_days is not None and tls_days < snap.ssl_min_days):
                    snap.ssl_min_days = tls_days
                    snap.ssl_summary = tls_summary
                elif not snap.ssl_summary:
                    snap.ssl_summary = tls_summary
        if db is not None and not cancel_ev.is_set():
            db.record_health_snapshot(snap)
        with lock:
            snapshots.append(snap)
        if on_server_done is not None:
            on_server_done(snap)

    with ThreadPoolExecutor(max_workers=effective_workers) as pool:
        futures = [pool.submit(scan_one, target) for target in targets]
        for fut in as_completed(futures):
            fut.result()

    return snapshots


def run_security_audit_sweep(
    targets: list[ServerTarget],
    runner: SshAliasRunner,
    workers: int,
    cancel_event: threading.Event | None = None,
    on_server_done: Callable[[ServerSecurityAudit], None] | None = None,
) -> list[ServerSecurityAudit]:
    """Collect read-only ServerSecurityAudit snapshots in parallel across target servers."""
    if not targets:
        return []

    effective_workers = 1 if len(targets) <= 1 else max(1, min(int(workers), len(targets)))
    cancel_ev = cancel_event or threading.Event()
    audits: list[ServerSecurityAudit] = []
    lock = threading.Lock()

    def audit_one(target: ServerTarget) -> None:
        if cancel_ev.is_set():
            return
        res = runner.collect_security_audit(target=target, cancel_event=cancel_ev)
        with lock:
            audits.append(res)
        if on_server_done is not None:
            on_server_done(res)

    with ThreadPoolExecutor(max_workers=effective_workers) as pool:
        futures = [pool.submit(audit_one, target) for target in targets]
        for fut in as_completed(futures):
            fut.result()

    return audits
