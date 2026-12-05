"""Batch update, connection-test, reboot, and rolling-reboot workflow controller."""

from datetime import datetime
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox
from typing import Callable

from ssh_updater.application.batch_runner import run_batch, run_rolling_reboot
from ssh_updater.domain.maintenance import is_within_window, load_maintenance_window
from ssh_updater.domain.models import RunLogEntry, ServerRunResult, ServerTarget
from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.infrastructure.notifier import load_notification_config, notify_batch_summary
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner, scrub_secret
from ssh_updater.ui.theme import (
    ACCENT_ERROR,
    ACCENT_INFO,
    ACCENT_SUCCESS,
    ACCENT_WARNING,
    BG_ERROR,
    BG_INFO,
    BG_SUCCESS,
    BG_WARNING,
    FG_ERROR,
    FG_INFO,
    FG_SUCCESS,
    FG_WARNING,
)
from ssh_updater.ui.views.dashboard_view import DashboardView
from ssh_updater.ui.views.history_view import HistoryView


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class BatchController:
    """Orchestrates background SSH update/check/test/reboot runs for the Dashboard."""

    def __init__(
        self,
        root: tk.Tk,
        db: DatabaseStore,
        runner: SshAliasRunner,
        ui_queue: queue.Queue,
        cancel_event: threading.Event,
        var_parallel: tk.StringVar,
        var_canary: tk.BooleanVar,
        var_stop_on_error: tk.BooleanVar,
        dashboard_view: DashboardView,
        history_view: HistoryView,
        switch_view: Callable[[str], None],
        is_running: Callable[[], bool],
        set_running: Callable[[bool], None],
        set_banner: Callable[[str, str, str, str], None],
        update_kpis: Callable[[], None],
    ) -> None:
        self.root = root
        self.db = db
        self.runner = runner
        self.ui_queue = ui_queue
        self.cancel_event = cancel_event
        self.var_parallel = var_parallel
        self.var_canary = var_canary
        self.var_stop_on_error = var_stop_on_error
        self.dashboard = dashboard_view
        self.history = history_view
        self._switch_view = switch_view
        self._is_running = is_running
        self._set_running = set_running
        self._set_banner = set_banner
        self._update_kpis = update_kpis

        self.run_results: dict[str, ServerRunResult] = {}
        self.active_workers = 1

    def _confirm_maintenance_override(self) -> bool:
        allowed, reason = is_within_window(load_maintenance_window(self.db))
        if allowed:
            return True
        return messagebox.askyesno(
            "Outside Maintenance Window",
            f"{reason}\n\nRun updates manually anyway?",
            parent=self.root,
        )

    def run_all(self) -> None:
        if self._is_running():
            return
        targets = self.dashboard.filtered_enabled_targets()
        if not targets:
            self._set_banner(
                "No enabled servers in the current view. Click '+ Add Server' or 'Import SSH Config'.",
                BG_WARNING,
                FG_WARNING,
                ACCENT_WARNING,
            )
            self.dashboard.append_log("\n[INFO] No enabled servers to run.\n", "warning")
            return
        if not self._confirm_maintenance_override():
            return
        self._start_batch(targets, check_only=False)

    def check_only(self) -> None:
        if self._is_running():
            return
        targets = self.dashboard.filtered_enabled_targets()
        if not targets:
            self._set_banner(
                "No enabled servers in the current view. Click '+ Add Server' or 'Import SSH Config'.",
                BG_WARNING,
                FG_WARNING,
                ACCENT_WARNING,
            )
            self.dashboard.append_log("\n[INFO] No enabled servers to check.\n", "warning")
            return
        self._start_batch(targets, check_only=True)

    def run_selected(self) -> None:
        if self._is_running():
            return
        selected_list = self.dashboard.selected_servers()
        if not selected_list:
            return
        if not self._confirm_maintenance_override():
            return
        self._start_batch(selected_list, check_only=False)

    def test_connection(self) -> None:
        if self._is_running():
            return
        selected = self.dashboard.selected_server()
        if selected is None:
            return

        self.cancel_event.clear()
        self._set_running(True)
        self._set_banner(f"Testing SSH & sudo connection to {selected.alias}...", BG_INFO, FG_INFO, ACCENT_INFO)
        self.dashboard.append_log(f"\n=== Testing connection to {selected.alias} ===\n", "info")

        row_id = self.dashboard.row_by_alias.get(selected.alias)
        if row_id:
            vals = list(self.dashboard.tree.item(row_id, "values"))
            vals[4] = "Testing connection..."
            self.dashboard.tree.item(row_id, values=tuple(vals), tags=("running",))

        def worker() -> None:
            ok, msg, detected = self.runner.test_connection(
                target=selected,
                on_output=lambda line: self.ui_queue.put(("log", scrub_secret(line, selected.sudo_password), "normal")),
                cancel_event=self.cancel_event,
            )
            self.ui_queue.put(("test_done", selected.alias, ok, msg, detected))

        threading.Thread(target=worker, daemon=True).start()

    def _start_batch(self, targets: list[ServerTarget], check_only: bool = False) -> None:
        self._switch_view("dashboard")
        self.run_results.clear()
        self.dashboard.reload_servers_table()
        self.cancel_event.clear()

        total = len(targets)
        try:
            requested_workers = int(self.var_parallel.get() or "3")
        except ValueError:
            requested_workers = 3
        workers = 1 if total <= 1 else max(1, min(requested_workers, total))
        self.active_workers = workers
        self._set_running(True)

        mode_label = "check-only" if check_only else "update"
        self._set_banner(
            f"Starting {mode_label} for {total} server(s) (parallel={workers})...",
            BG_INFO,
            FG_INFO,
            ACCENT_INFO,
        )
        self.dashboard.append_log(
            f"\n=== Starting {mode_label} batch for {total} server(s) (workers={workers}) ===\n",
            "info",
        )

        def on_server_start(idx: int, count: int, target: ServerTarget) -> None:
            self.ui_queue.put(("log", f"\n--- [{idx + 1}/{count}] {target.alias} ---\n", "info"))

        def on_output(target: ServerTarget, clean_line: str) -> None:
            ui_line = f"[{target.alias}] {clean_line}" if (workers > 1 and clean_line.strip()) else clean_line
            self.ui_queue.put(("log", ui_line, "normal"))

        def on_stage(idx: int, alias: str, count: int, stage: str) -> None:
            self.ui_queue.put(("server_stage", idx, alias, count, stage))

        def on_server_done(result: ServerRunResult, _status: str, finished_at: str) -> None:
            self.ui_queue.put(("server_done", result, finished_at))

        def coordinator() -> None:
            try:
                run_batch(
                    targets=targets,
                    db=self.db,
                    runner=self.runner,
                    workers=workers,
                    check_only=check_only,
                    stop_on_error=bool(self.var_stop_on_error.get()),
                    canary=bool(self.var_canary.get()),
                    cancel_event=self.cancel_event,
                    on_server_start=on_server_start,
                    on_output=on_output,
                    on_stage=on_stage,
                    on_server_done=on_server_done,
                )
            except Exception as exc:
                self.ui_queue.put(("log", f"\n[INTERNAL ERROR] {exc}\n", "error"))

            self.ui_queue.put(("all_done", self.cancel_event.is_set(), check_only, total))

        threading.Thread(target=coordinator, daemon=True).start()

    def stop(self) -> None:
        if self._is_running():
            self.cancel_event.set()
            self.runner.terminate_active()
            self._set_banner("Stopping active operations...", BG_WARNING, FG_WARNING, ACCENT_WARNING)
            self.dashboard.append_log("\n[STOPPING...]\n", "warning")

    def reboot_selected(self) -> None:
        if self._is_running():
            return
        selected = self.dashboard.selected_server()
        if selected is None:
            return

        if not messagebox.askyesno(
            "Confirm Reboot",
            f"Reboot server '{selected.alias}' now?\n\nActive services and SSH sessions on '{selected.alias}' will restart.",
        ):
            return

        self.cancel_event.clear()
        self._set_running(True)
        self._set_banner(f"Rebooting {selected.alias}...", BG_WARNING, FG_WARNING, ACCENT_WARNING)
        self.dashboard.append_log(f"\n=== Rebooting {selected.alias} ===\n", "warning")

        def worker() -> None:
            started_at = _now_str()
            t0 = time.monotonic()
            lines: list[str] = []

            def on_output(line: str) -> None:
                clean_line = scrub_secret(line, selected.sudo_password)
                lines.append(clean_line)
                self.ui_queue.put(("log", clean_line, "normal"))

            ok, msg = self.runner.reboot_server(
                target=selected,
                on_output=on_output,
                cancel_event=self.cancel_event,
            )
            finished_at = _now_str()
            duration_sec = round(time.monotonic() - t0, 2)
            status = "reboot_initiated" if ok else "reboot_failed"

            self.db.record_run(
                RunLogEntry(
                    alias=selected.alias,
                    action="reboot",
                    batch_id=datetime.now().strftime("%Y%m%d-%H%M%S"),
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_sec=duration_sec,
                    status=status,
                    success=ok,
                    error_message="" if ok else scrub_secret(msg, selected.sudo_password),
                    output_log=scrub_secret("".join(lines), selected.sudo_password),
                )
            )
            if ok:
                self.db.update_server_last_run(
                    alias=selected.alias,
                    status=status,
                    updates_found=selected.last_updates,
                    reboot_required=False,
                    reboot_packages=[],
                    finished_at=finished_at,
                )

            self.ui_queue.put(("reboot_done", selected.alias, ok, msg, finished_at))

        threading.Thread(target=worker, daemon=True).start()

    def rolling_reboot(self) -> None:
        if self._is_running():
            return
        selected_list = self.dashboard.selected_servers()
        pool = selected_list if selected_list else self.dashboard.servers
        reboot_targets = [
            s
            for s in pool
            if (s.alias in self.run_results and self.run_results[s.alias].reboot_required)
            or s.last_reboot_required
        ]
        if not reboot_targets and selected_list:
            reboot_targets = [
                s
                for s in self.dashboard.servers
                if (s.alias in self.run_results and self.run_results[s.alias].reboot_required)
                or s.last_reboot_required
            ]
        if not reboot_targets:
            return

        aliases_preview = ", ".join(s.alias for s in reboot_targets)
        if not messagebox.askyesno(
            "Confirm Rolling Reboot",
            f"Sequentially reboot {len(reboot_targets)} server(s) one at a time and wait for SSH reconnect?\n\n"
            f"Targets: {aliases_preview}",
        ):
            return

        self._switch_view("dashboard")
        self.cancel_event.clear()
        self._set_running(True)
        self._set_banner(
            f"Starting rolling reboot for {len(reboot_targets)} server(s)...",
            BG_WARNING,
            FG_WARNING,
            ACCENT_WARNING,
        )
        self.dashboard.append_log(
            f"\n=== Rolling Reboot ({len(reboot_targets)} server(s)) ===\n",
            "warning",
        )

        def on_server_start(idx: int, total: int, target: ServerTarget) -> None:
            self.ui_queue.put(("log", f"\n--- [{idx + 1}/{total}] Rebooting {target.alias} ---\n", "warning"))

        def on_output(_target: ServerTarget, clean_line: str) -> None:
            self.ui_queue.put(("log", clean_line, "normal"))

        def on_server_done(alias: str, ok: bool, msg: str, finished_at: str) -> None:
            self.ui_queue.put(("rolling_reboot_item_done", alias, ok, msg, finished_at))

        def worker() -> None:
            outcomes = run_rolling_reboot(
                targets=reboot_targets,
                db=self.db,
                runner=self.runner,
                cancel_event=self.cancel_event,
                on_server_start=on_server_start,
                on_output=on_output,
                on_server_done=on_server_done,
            )
            self.ui_queue.put(("rolling_reboot_all_done", outcomes, len(reboot_targets)))

        threading.Thread(target=worker, daemon=True).start()

    def handle_server_stage(self, idx: int, alias: str, total: int, stage: str) -> None:
        stage_labels = {
            "connecting": "Connecting...",
            "pre_update": "Running pre-update hook...",
            "updating": "Checking for updates...",
            "upgrading": "Installing updates...",
            "checking_reboot": "Checking reboot status...",
            "health_check": "Running health check...",
        }
        label = stage_labels.get(stage, stage)
        if self.active_workers > 1:
            self._set_banner(
                f"Running {total} server(s) (parallel={self.active_workers}) — {alias}: {label}",
                BG_INFO,
                FG_INFO,
                ACCENT_INFO,
            )
        else:
            self._set_banner(f"Running {idx + 1}/{total}: {alias} — {label}", BG_INFO, FG_INFO, ACCENT_INFO)

        row_id = self.dashboard.row_by_alias.get(alias)
        if row_id:
            vals = list(self.dashboard.tree.item(row_id, "values"))
            vals[4] = label
            self.dashboard.tree.item(row_id, values=tuple(vals), tags=("running",))

    def handle_server_done(self, result: ServerRunResult, finished_at: str) -> None:
        self.run_results[result.alias] = result
        row_id = self.dashboard.row_by_alias.get(result.alias)
        current_vals = self.dashboard.tree.item(row_id, "values") if row_id else None
        group_label = str(current_vals[1]) if current_vals else "General"
        distro_label = str(current_vals[2]) if current_vals else "Auto"
        enabled_label = str(current_vals[3]) if current_vals else "Yes"

        if result.cancelled:
            if row_id:
                self.dashboard.tree.item(
                    row_id,
                    values=(
                        result.alias,
                        group_label,
                        distro_label,
                        enabled_label,
                        "Cancelled",
                        "-",
                        "-",
                        finished_at,
                    ),
                    tags=("cancelled",),
                )
            self.dashboard.append_log(f"[{result.alias}] Cancelled.\n", "warning")
            self.history.refresh()
            self._update_kpis()
            return

        if not result.success:
            if row_id:
                self.dashboard.tree.item(
                    row_id,
                    values=(
                        result.alias,
                        group_label,
                        distro_label,
                        enabled_label,
                        f"Failed: {result.error_message}",
                        "-",
                        "-",
                        finished_at,
                    ),
                    tags=("error",),
                )
            self.dashboard.append_log(f"[{result.alias}] ERROR: {result.error_message}\n", "error")
            self.history.refresh()
            self._update_kpis()
            return

        if result.check_only and result.updates_found > 0:
            status_text = "Updates available (check only)"
            updates_text = f"{result.updates_found} available"
            base_tag = "updates"
        elif result.upgraded:
            status_text = "Upgraded"
            updates_text = f"{result.updates_found} upgraded"
            base_tag = "upgraded"
        else:
            status_text = "Up to date (skipped upgrade)"
            updates_text = "0 (skipped)"
            base_tag = "uptodate"

        if result.reboot_required:
            pkgs = ", ".join(result.reboot_packages)
            reboot_text = f"YES ({pkgs})" if pkgs else "YES"
            tag = "reboot"
            self.dashboard.append_log(
                f"[{result.alias}] {status_text} — *** REBOOT REQUIRED *** {f'({pkgs})' if pkgs else ''}\n",
                "warning",
            )
        else:
            reboot_text = "No"
            tag = base_tag
            log_tag = "warning" if base_tag == "updates" else "success"
            self.dashboard.append_log(f"[{result.alias}] {status_text} — No reboot required.\n", log_tag)

        if row_id:
            self.dashboard.tree.item(
                row_id,
                values=(
                    result.alias,
                    group_label,
                    distro_label,
                    enabled_label,
                    status_text,
                    updates_text,
                    reboot_text,
                    finished_at,
                ),
                tags=(tag,),
            )
        self.history.refresh()
        self._update_kpis()

    def handle_all_done(self, cancelled: bool, check_only: bool, total: int) -> None:
        upgraded = sum(1 for r in self.run_results.values() if r.success and r.upgraded)
        with_updates = sum(1 for r in self.run_results.values() if r.success and r.updates_found > 0)
        reboots = sum(1 for r in self.run_results.values() if r.success and r.reboot_required)
        failed = sum(1 for r in self.run_results.values() if not r.success and not r.cancelled)

        if cancelled:
            self._set_banner(
                f"Cancelled: {len(self.run_results)}/{total} processed | {upgraded} upgraded | {reboots} needs reboot | {failed} failed",
                BG_WARNING,
                FG_WARNING,
                ACCENT_WARNING,
            )
        else:
            if check_only:
                summary = f"Check complete: {total} checked | {with_updates} with updates | {reboots} needs reboot | {failed} failed"
            else:
                summary = f"All done: {total} checked | {upgraded} upgraded | {reboots} needs reboot | {failed} failed"

            if failed > 0:
                self._set_banner(summary, BG_ERROR, FG_ERROR, ACCENT_ERROR)
            elif reboots > 0 or (check_only and with_updates > 0):
                self._set_banner(summary, BG_WARNING, FG_WARNING, ACCENT_WARNING)
            else:
                self._set_banner(summary, BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
            self.dashboard.append_log(f"\n=== {summary} ===\n", "info")

        self.dashboard.refresh_servers_snapshot()
        self._update_kpis()
        self.history.refresh()
        self._set_running(False)

        if not cancelled and self.run_results:
            cfg = load_notification_config(self.db)
            if cfg.desktop_enabled or cfg.webhook_type != "none":
                snapshot = list(self.run_results.values())
                threading.Thread(
                    target=lambda: notify_batch_summary(cfg, snapshot, check_only=check_only),
                    daemon=True,
                ).start()

    def handle_test_done(self, alias: str, ok: bool, msg: str, _detected: str) -> None:
        ep = self.dashboard.ssh_endpoint_for(alias)
        full_msg = f"{msg} [{ep}]" if ep else msg
        row_id = self.dashboard.row_by_alias.get(alias)
        if row_id:
            vals = list(self.dashboard.tree.item(row_id, "values"))
            vals[4] = "Connection OK" if ok else f"Test failed: {msg}"
            self.dashboard.tree.item(row_id, values=tuple(vals), tags=("uptodate" if ok else "error",))

        if ok:
            self._set_banner(f"[{alias}] {full_msg}", BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
            self.dashboard.append_log(f"[{alias}] {full_msg}\n", "success")
        else:
            self._set_banner(f"[{alias}] {full_msg}", BG_ERROR, FG_ERROR, ACCENT_ERROR)
            self.dashboard.append_log(f"[{alias}] ERROR: {full_msg}\n", "error")

        self._set_running(False)

    def handle_reboot_done(self, alias: str, ok: bool, msg: str, finished_at: str) -> None:
        row_id = self.dashboard.row_by_alias.get(alias)
        if row_id:
            vals = list(self.dashboard.tree.item(row_id, "values"))
            if ok:
                vals[4] = "Reboot initiated"
                vals[6] = "No"
                vals[7] = finished_at
                self.dashboard.tree.item(row_id, values=tuple(vals), tags=("uptodate",))
                if alias in self.run_results:
                    self.run_results[alias].reboot_required = False
            else:
                vals[4] = f"Reboot failed: {msg}"
                vals[7] = finished_at
                self.dashboard.tree.item(row_id, values=tuple(vals), tags=("error",))

        if ok:
            self._set_banner(msg, BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
            self.dashboard.append_log(f"\n[REBOOT] {msg}\n", "success")
        else:
            self._set_banner(f"Reboot failed: {msg}", BG_ERROR, FG_ERROR, ACCENT_ERROR)
            self.dashboard.append_log(f"\n[ERROR] {msg}\n", "error")

        self.dashboard.refresh_servers_snapshot()
        self._update_kpis()
        self.history.refresh()
        self._set_running(False)

    def handle_rolling_reboot_item_done(self, alias: str, ok: bool, msg: str, finished_at: str) -> None:
        row_id = self.dashboard.row_by_alias.get(alias)
        if row_id:
            vals = list(self.dashboard.tree.item(row_id, "values"))
            if ok:
                vals[4] = "Back online"
                vals[6] = "No"
                vals[7] = finished_at
                self.dashboard.tree.item(row_id, values=tuple(vals), tags=("uptodate",))
                if alias in self.run_results:
                    self.run_results[alias].reboot_required = False
            else:
                vals[4] = f"Reboot failed: {msg}"
                vals[7] = finished_at
                self.dashboard.tree.item(row_id, values=tuple(vals), tags=("error",))

    def handle_rolling_reboot_all_done(self, outcomes: list[tuple[str, bool, str]], total: int) -> None:
        succeeded = sum(1 for _a, ok, _m in outcomes if ok)
        failed = sum(1 for _a, ok, _m in outcomes if not ok)
        summary = f"Rolling reboot finished: {succeeded}/{total} online | {failed} failed"
        if failed > 0:
            self._set_banner(summary, BG_ERROR, FG_ERROR, ACCENT_ERROR)
            self.dashboard.append_log(f"\n=== {summary} ===\n", "error")
        else:
            self._set_banner(summary, BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
            self.dashboard.append_log(f"\n=== {summary} ===\n", "success")

        self.dashboard.refresh_servers_snapshot()
        self._update_kpis()
        self.history.refresh()
        self._set_running(False)
