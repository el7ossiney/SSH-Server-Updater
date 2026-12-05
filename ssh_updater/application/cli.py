"""Headless CLI runner for scheduled updates via Windows Task Scheduler / cron."""

import argparse
from pathlib import Path
import sys
import threading

from ssh_updater import resolve_data_dir
from ssh_updater.application.batch_runner import resolve_run_status, run_batch
from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.domain.models import ServerRunResult
from ssh_updater.infrastructure.notifier import load_notification_config, notify_batch_summary
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner


def _default_db_path() -> Path:
    return resolve_data_dir() / "updater.db"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="SSH-Server-Updater",
        description="Run SSH server checks/updates headlessly using updater.db.",
    )
    parser.add_argument("--headless", action="store_true", help="Run without opening the GUI.")
    parser.add_argument("--check-only", action="store_true", help="Check for updates without installing.")
    parser.add_argument("--group", default="", help="Only run enabled servers in this group.")
    parser.add_argument("--alias", default="", help="Only run a single specific server alias.")
    parser.add_argument("--parallel", type=int, default=3, help="Max concurrent SSH workers (1-10).")
    parser.add_argument("--security-only", action="store_true", help="Install security updates only.")
    parser.add_argument("--notify", action="store_true", help="Send desktop/webhook notifications.")
    parser.add_argument("--db", default="", help="Path to SQLite updater.db file.")
    return parser


def run_cli(
    argv: list[str] | None = None,
    db_path: Path | None = None,
    runner: SshAliasRunner | None = None,
) -> int:
    """Execute headless update/check batch and return exit code (0=ok, 1=fail, 2=empty)."""
    args = build_parser().parse_args(argv)
    resolved_db = Path(args.db) if args.db else (Path(db_path) if db_path else _default_db_path())
    db = DatabaseStore(resolved_db)
    active_runner = runner or SshAliasRunner()

    if args.alias.strip():
        targets = [s for s in db.list_servers(only_enabled=False) if s.alias == args.alias.strip()]
    else:
        targets = db.list_servers(only_enabled=True, group_name=args.group.strip() or None)

    if not targets:
        print("No matching servers found in database.", file=sys.stderr)
        return 2

    print_lock = threading.Lock()

    def on_server_done(res: ServerRunResult, status: str, _finished: str) -> None:
        with print_lock:
            reboot_note = " [REBOOT REQUIRED]" if res.reboot_required else ""
            err_note = f" ({res.error_message})" if res.error_message else ""
            print(f"[{res.alias}] {status} | updates={res.updates_found}{reboot_note}{err_note}")

    results = run_batch(
        targets=targets,
        db=db,
        runner=active_runner,
        workers=max(1, min(int(args.parallel), 10)),
        check_only=args.check_only,
        security_only=args.security_only,
        on_server_done=on_server_done,
    )

    if args.notify:
        notify_batch_summary(load_notification_config(db), results, check_only=args.check_only)

    failed = sum(1 for r in results if not r.success)
    return 1 if failed > 0 else 0


if __name__ == "__main__":
    raise SystemExit(run_cli())
