"""Headless CLI runner for scheduled updates via Windows Task Scheduler / cron."""

import argparse
import json
from pathlib import Path
import sys
import threading

from ssh_updater import APP_VERSION, resolve_data_dir
from ssh_updater.application.batch_runner import resolve_run_status, run_batch, run_rolling_reboot
from ssh_updater.domain.maintenance import is_within_window, load_maintenance_window
from ssh_updater.domain.models import ServerRunResult
from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.infrastructure.notifier import load_notification_config, notify_batch_summary
from ssh_updater.infrastructure.profile_io import export_profile, import_profile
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
    parser.add_argument("--canary", action="store_true", help="Run first server alone and halt batch on failure.")
    parser.add_argument("--stop-on-error", action="store_true", help="Stop starting queued servers on first error.")
    parser.add_argument("--rolling-reboot", action="store_true", help="Reboot servers needing restart sequentially.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON summary to stdout.")
    parser.add_argument("--notify", action="store_true", help="Send desktop/webhook notifications.")
    parser.add_argument("--export-profile", default="", help="Export non-secret profile JSON to path and exit.")
    parser.add_argument("--import-profile", default="", help="Import profile JSON from path and exit.")
    parser.add_argument("--overwrite-profile", action="store_true", help="Overwrite existing servers during import.")
    parser.add_argument("--html-report", default="", help="Export execution summary report as HTML file.")
    parser.add_argument("--ignore-maintenance", action="store_true", help="Bypass configured maintenance window.")
    parser.add_argument("--db", default="", help="Path to SQLite updater.db file.")
    return parser


def _handle_profile_cli(args: argparse.Namespace, db: DatabaseStore) -> int | None:
    if args.export_profile.strip():
        try:
            count = export_profile(db, Path(args.export_profile.strip()))
            if args.json:
                print(json.dumps({"action": "export_profile", "exported_servers": count}, ensure_ascii=False))
            else:
                print(f"Exported {count} server(s) to {args.export_profile.strip()}.")
            return 0
        except Exception as exc:
            if args.json:
                print(json.dumps({"action": "export_profile", "error": str(exc)}, ensure_ascii=False))
            else:
                print(f"Export failed: {exc}", file=sys.stderr)
            return 1

    if args.import_profile.strip():
        try:
            added, updated = import_profile(
                db,
                Path(args.import_profile.strip()),
                overwrite_existing=bool(args.overwrite_profile),
            )
            if args.json:
                print(
                    json.dumps(
                        {"action": "import_profile", "added": added, "updated": updated},
                        ensure_ascii=False,
                    )
                )
            else:
                print(f"Imported profile: {added} added, {updated} updated.")
            return 0
        except Exception as exc:
            if args.json:
                print(json.dumps({"action": "import_profile", "error": str(exc)}, ensure_ascii=False))
            else:
                print(f"Import failed: {exc}", file=sys.stderr)
            return 1

    return None


def run_cli(
    argv: list[str] | None = None,
    db_path: Path | None = None,
    runner: SshAliasRunner | None = None,
) -> int:
    """Execute headless update/check batch and return exit code (0=ok, 1=fail, 2=empty)."""
    args = build_parser().parse_args(argv)
    resolved_db = Path(args.db) if args.db else (Path(db_path) if db_path else _default_db_path())
    db = DatabaseStore(resolved_db)

    profile_code = _handle_profile_cli(args, db)
    if profile_code is not None:
        return profile_code

    if not args.check_only and not args.ignore_maintenance:
        maint = load_maintenance_window(db)
        allowed, reason = is_within_window(maint)
        if not allowed:
            if args.json:
                print(
                    json.dumps(
                        {
                            "version": APP_VERSION,
                            "mode": "update",
                            "skipped_maintenance": True,
                            "error": reason,
                            "results": [],
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print(f"Update skipped: {reason}", file=sys.stderr)
            return 3

    active_runner = runner or SshAliasRunner()

    if args.alias.strip():
        targets = [s for s in db.list_servers(only_enabled=False) if s.alias == args.alias.strip()]
    else:
        targets = db.list_servers(only_enabled=True, group_name=args.group.strip() or None)

    if not targets:
        if args.json:
            print(
                json.dumps(
                    {
                        "version": APP_VERSION,
                        "mode": "check" if args.check_only else "update",
                        "error": "No matching servers found in database.",
                        "results": [],
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print("No matching servers found in database.", file=sys.stderr)
        return 2

    print_lock = threading.Lock()

    def on_server_done(res: ServerRunResult, status: str, _finished: str) -> None:
        if args.json:
            return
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
        stop_on_error=args.stop_on_error,
        canary=args.canary,
        on_server_done=on_server_done,
    )

    rolling_outcomes: list[tuple[str, bool, str]] = []
    if args.rolling_reboot and not args.check_only:
        reboot_aliases = {r.alias for r in results if r.success and r.reboot_required}
        reboot_targets = [t for t in targets if t.alias in reboot_aliases]
        if reboot_targets:
            def on_reboot_done(alias: str, ok: bool, msg: str, _finished: str) -> None:
                if not args.json:
                    state = "OK" if ok else "FAILED"
                    print(f"[REBOOT {alias}] {state}: {msg}")

            rolling_outcomes = run_rolling_reboot(
                targets=reboot_targets,
                db=db,
                runner=active_runner,
                on_server_done=on_reboot_done,
            )

    if args.notify:
        notify_batch_summary(load_notification_config(db), results, check_only=args.check_only)

    if args.html_report.strip():
        db.export_logs_html(Path(args.html_report.strip()))

    failed = sum(1 for r in results if not r.success)
    reboot_failed = sum(1 for _a, ok, _m in rolling_outcomes if not ok)

    if args.json:
        payload: dict[str, object] = {
            "version": APP_VERSION,
            "mode": "check" if args.check_only else "update",
            "summary": {
                "targeted": len(targets),
                "processed": len(results),
                "upgraded": sum(1 for r in results if r.success and r.upgraded),
                "with_updates": sum(1 for r in results if r.success and r.updates_found > 0),
                "reboot_required": sum(1 for r in results if r.success and r.reboot_required),
                "failed": failed,
            },
            "results": [
                {
                    "alias": r.alias,
                    "status": resolve_run_status(r, args.check_only),
                    "success": r.success,
                    "updates_found": r.updates_found,
                    "upgraded": r.upgraded,
                    "packages": r.packages,
                    "reboot_required": r.reboot_required,
                    "reboot_packages": r.reboot_packages,
                    "health_ok": r.health_ok,
                    "error_message": r.error_message,
                }
                for r in results
            ],
        }
        if args.rolling_reboot:
            payload["rolling_reboots"] = [
                {"alias": alias, "success": ok, "message": msg}
                for alias, ok, msg in rolling_outcomes
            ]
        print(json.dumps(payload, indent=2, ensure_ascii=False))

    return 1 if (failed > 0 or reboot_failed > 0) else 0


if __name__ == "__main__":
    raise SystemExit(run_cli())
