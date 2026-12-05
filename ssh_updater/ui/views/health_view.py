"""Health & Inventory view for parallel OS, disk, memory, and load snapshots."""

import csv
from datetime import datetime
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Callable

from ssh_updater.application.batch_runner import run_health_sweep
from ssh_updater.domain.health import (
    HealthThresholds,
    classify_health_snapshot,
    is_health_alert,
    load_health_thresholds,
)
from ssh_updater.domain.models import ServerHealthSnapshot, ServerTarget
from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.infrastructure.log_exporters import sanitize_csv_cell
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner
from ssh_updater.ui.dialogs import SecurityAuditDialog
from ssh_updater.ui.theme import (
    ACCENT_INFO,
    ACCENT_SUCCESS,
    ACCENT_WARNING,
    BG_INFO,
    BG_SUCCESS,
    BG_SURFACE,
    BG_TERMINAL,
    BG_WARNING,
    BORDER,
    FG_INFO,
    FG_MUTED,
    FG_SUCCESS,
    FG_WARNING,
    FONT_SMALL,
    make_button,
    make_card,
)
from ssh_updater.ui.views import attach_tree_context_menu, configure_tree_tags


class HealthView:
    """Manages Health & Inventory table, threshold coloring, and CSV export."""

    def __init__(
        self,
        parent: tk.Frame,
        root: tk.Tk,
        runner: SshAliasRunner,
        ui_queue: queue.Queue,
        cancel_event: threading.Event,
        var_parallel: tk.StringVar,
        get_selected_servers: Callable[[], list[ServerTarget]],
        get_enabled_targets: Callable[[], list[ServerTarget]],
        is_running: Callable[[], bool],
        set_running: Callable[[bool], None],
        set_banner: Callable[[str, str, str, str], None],
        server_actions: dict[str, Callable[[str], None]] | None = None,
        db: DatabaseStore | None = None,
    ) -> None:
        self.root = root
        self.db = db
        self.runner = runner
        self.ui_queue = ui_queue
        self.cancel_event = cancel_event
        self.var_parallel = var_parallel
        self._get_selected_servers = get_selected_servers
        self._get_enabled_targets = get_enabled_targets
        self._is_running = is_running
        self._set_running = set_running
        self._set_banner = set_banner
        self._server_actions = server_actions or {}

        self.snapshots: list[ServerHealthSnapshot] = []
        self._deltas: dict[str, tuple[int | None, int | None]] = {}
        self.var_thresholds = tk.StringVar(value="")
        self._build(parent)
        self.refresh_thresholds_label()

    def _build(self, parent: tk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        bar = make_card(parent, padx=14, pady=10, bg=BG_SURFACE)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        self.btn_scan = make_button(
            bar, "Scan Health Now", self._on_scan_health, variant="primary", padx=14, pady=6
        )
        self.btn_scan.pack(side="left", padx=(0, 8))

        self.btn_services = make_button(bar, "Services", self._on_open_services, padx=12, pady=6)
        self.btn_services.pack(side="left", padx=(0, 8))

        self.btn_docker = make_button(bar, "Docker", self._on_open_docker, padx=12, pady=6)
        self.btn_docker.pack(side="left", padx=(0, 8))

        self.btn_audit = make_button(bar, "Security Audit", self._on_open_security_audit, padx=12, pady=6)
        self.btn_audit.pack(side="left", padx=(0, 8))

        self.btn_history = make_button(bar, "History", self._on_open_health_history, padx=12, pady=6)
        self.btn_history.pack(side="left", padx=(0, 8))

        make_button(bar, "Export Inventory CSV", self._on_export_csv, padx=12, pady=6).pack(side="left")
        tk.Label(
            bar,
            textvariable=self.var_thresholds,
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
        ).pack(side="right")

        card = make_card(parent, padx=12, pady=10, bg=BG_SURFACE)
        card.grid(row=1, column=0, sticky="nsew")
        card.grid_rowconfigure(0, weight=1)
        card.grid_columnconfigure(0, weight=1)

        wrap = tk.Frame(card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        wrap.grid(row=0, column=0, sticky="nsew")
        wrap.grid_rowconfigure(0, weight=1)
        wrap.grid_columnconfigure(0, weight=1)

        hcols = ("alias", "status", "os", "kernel", "uptime", "disk", "memory", "load", "ssl", "checked")
        self.tree = ttk.Treeview(
            wrap,
            columns=hcols,
            show="headings",
            style="Modern.Treeview",
            selectmode="browse",
        )
        hheadings = [
            ("alias", "Alias", 115, 85, "w", False),
            ("status", "Health", 80, 68, "center", False),
            ("os", "OS", 155, 100, "w", True),
            ("kernel", "Kernel", 120, 85, "w", False),
            ("uptime", "Uptime", 135, 95, "w", True),
            ("disk", "Disk /", 105, 80, "w", False),
            ("memory", "Memory", 130, 95, "w", False),
            ("load", "Load Avg", 115, 90, "w", False),
            ("ssl", "SSL Expiry", 130, 95, "w", False),
            ("checked", "Checked At", 135, 105, "w", False),
        ]
        for col_id, text, width, minw, anchor, stretch in hheadings:
            self.tree.heading(col_id, text=text, anchor=anchor)
            self.tree.column(col_id, width=width, minwidth=minw, anchor=anchor, stretch=stretch)

        configure_tree_tags(self.tree)
        self.tree.grid(row=0, column=0, sticky="nsew")
        attach_tree_context_menu(self.tree, self._build_context_menu_items)

        scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview, style="Vertical.TScrollbar")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)

    def _build_context_menu_items(self, iid: str) -> list[tuple[str, Callable[[], None]] | None]:
        values = self.tree.item(iid, "values")
        alias = str(values[0]) if values else iid
        items: list[tuple[str, Callable[[], None]] | None] = []
        if "open_terminal" in self._server_actions:
            items.append(("Open SSH Terminal", lambda a=alias: self._server_actions["open_terminal"](a)))
        if "inspect_services" in self._server_actions:
            items.append(("Inspect Services...", lambda a=alias: self._server_actions["inspect_services"](a)))
        if "inspect_docker" in self._server_actions:
            items.append(("Inspect Docker...", lambda a=alias: self._server_actions["inspect_docker"](a)))
        if "file_transfer" in self._server_actions:
            items.append(("Transfer File (SCP)...", lambda a=alias: self._server_actions["file_transfer"](a)))
        if items and "copy_alias" in self._server_actions:
            items.append(None)
        if "copy_alias" in self._server_actions:
            items.append(("Copy Alias", lambda a=alias: self._server_actions["copy_alias"](a)))
        return items

    def refresh_buttons(self, running: bool) -> None:
        self.btn_scan.configure(state="disabled" if running else "normal")

    def _on_open_services(self) -> None:
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("Select Server", "Select a server row in the Health table first.", parent=self.root)
            return
        values = self.tree.item(sel[0], "values")
        alias = str(values[0]) if values else sel[0]
        if "inspect_services" in self._server_actions:
            self._server_actions["inspect_services"](alias)

    def _on_open_docker(self) -> None:
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("Select Server", "Select a server row in the Health table first.", parent=self.root)
            return
        values = self.tree.item(sel[0], "values")
        alias = str(values[0]) if values else sel[0]
        if "inspect_docker" in self._server_actions:
            self._server_actions["inspect_docker"](alias)

    def _on_open_security_audit(self) -> None:
        if self._is_running():
            return
        targets = self._get_selected_servers() or self._get_enabled_targets()
        if not targets:
            messagebox.showinfo("No Servers", "Add/enable servers or select rows to audit.", parent=self.root)
            return
        try:
            workers = max(1, min(int(self.var_parallel.get() or "3"), len(targets)))
        except ValueError:
            workers = 1
        dlg = SecurityAuditDialog(self.root, targets, self.runner, workers=workers)
        self.root.wait_window(dlg)

    def _on_open_health_history(self) -> None:
        if self.db is None:
            return
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("Select Server", "Select a server row in the Health table first.", parent=self.root)
            return
        values = self.tree.item(sel[0], "values")
        alias = str(values[0]) if values else sel[0]
        rows = self.db.list_health_history(alias, limit=30)

        win = tk.Toplevel(self.root)
        win.title(f"Health History — {alias}")
        win.geometry("760x440")
        win.configure(bg=BG_SURFACE)
        win.transient(self.root)
        win.grab_set()
        win.bind("<Escape>", lambda _e: win.destroy())

        body = tk.Frame(win, bg=BG_SURFACE, padx=16, pady=14)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(1, weight=1)

        hdr = tk.Frame(body, bg=BG_SURFACE)
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        tk.Label(
            hdr,
            text=f"Recent Health Snapshots for {alias} ({len(rows)})",
            bg=BG_SURFACE,
            fg="#f8fafc",
            font=FONT_SMALL,
        ).pack(side="left")

        def prune_old() -> None:
            days = simpledialog.askinteger(
                "Clean Old Health Logs",
                "Delete health history records older than how many days?",
                initialvalue=30,
                minvalue=0,
                maxvalue=3650,
                parent=win,
            )
            if days is None or self.db is None:
                return
            deleted = self.db.prune_health_logs_older_than(days)
            self._set_banner(f"Deleted {deleted} old health log(s).", BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
            win.destroy()

        make_button(hdr, "Clean Old...", prune_old, variant="secondary", padx=10, pady=4).pack(side="right")

        wrap = tk.Frame(body, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        wrap.grid(row=1, column=0, sticky="nsew", pady=(0, 8))
        wrap.grid_rowconfigure(0, weight=1)
        wrap.grid_columnconfigure(0, weight=1)

        htree = ttk.Treeview(
            wrap,
            columns=("checked", "status", "disk", "mem", "load", "ssl"),
            show="headings",
            style="Modern.Treeview",
        )
        for cid, text, w in (
            ("checked", "Checked At", 145),
            ("status", "Status", 80),
            ("disk", "Disk /", 120),
            ("mem", "Memory", 140),
            ("load", "Load Avg", 120),
            ("ssl", "SSL Expiry", 120),
        ):
            htree.heading(cid, text=text, anchor="w")
            htree.column(cid, width=w, anchor="w")
        configure_tree_tags(htree)
        htree.grid(row=0, column=0, sticky="nsew")

        t = self._current_thresholds()
        for snap in rows:
            lbl, sev = classify_health_snapshot(snap, thresholds=t)
            tag = {"offline": "error", "critical": "error", "warning": "updates", "healthy": "uptodate"}.get(sev, "uptodate")
            d_str = f"{snap.disk_used_pct}% ({snap.disk_free})" if snap.disk_used_pct >= 0 else "-"
            m_str = f"{snap.mem_used_pct}% ({snap.mem_summary})" if snap.mem_used_pct >= 0 else "-"
            htree.insert(
                "",
                tk.END,
                values=(snap.checked_at, lbl, d_str, m_str, snap.load_avg or "-", snap.ssl_summary or "-"),
                tags=(tag,),
            )

        make_button(body, "Close", win.destroy, variant="secondary", padx=12, pady=4).grid(
            row=2, column=0, sticky="e"
        )

    def _on_scan_health(self) -> None:
        if self._is_running():
            return
        targets = self._get_selected_servers() or self._get_enabled_targets()
        if not targets:
            messagebox.showinfo("No Servers", "Add/enable servers or select rows to scan.", parent=self.root)
            return
        try:
            workers = max(1, min(int(self.var_parallel.get() or "3"), len(targets)))
        except ValueError:
            workers = 1

        self.snapshots.clear()
        for item_id in self.tree.get_children():
            self.tree.delete(item_id)
        for srv in targets:
            self.tree.insert(
                "",
                tk.END,
                iid=srv.alias,
                values=(srv.alias, "Scanning...", "-", "-", "-", "-", "-", "-", "-", "-"),
                tags=("running",),
            )

        self.cancel_event.clear()
        self._set_running(True)
        self._set_banner(f"Scanning health & inventory for {len(targets)} server(s)...", BG_INFO, FG_INFO, ACCENT_INFO)

        def on_done(snap: ServerHealthSnapshot) -> None:
            self.ui_queue.put(("health_item_done", snap))

        def worker() -> None:
            snaps = run_health_sweep(
                targets=targets,
                runner=self.runner,
                workers=workers,
                cancel_event=self.cancel_event,
                on_server_done=on_done,
                db=self.db,
            )
            self.ui_queue.put(("health_all_done", snaps, len(targets)))

        threading.Thread(target=worker, daemon=True).start()

    def _current_thresholds(self) -> HealthThresholds:
        return load_health_thresholds(self.db) if self.db is not None else HealthThresholds()

    def refresh_thresholds_label(self) -> None:
        t = self._current_thresholds()
        self.var_thresholds.set(
            f"Thresholds: Warn (Disk>={t.disk_warn_pct}% / RAM>={t.mem_warn_pct}% / SSL<{t.ssl_warn_days}d) "
            f"| Crit (Disk>={t.disk_crit_pct}% / RAM>={t.mem_crit_pct}% / SSL<={t.ssl_crit_days}d)"
        )

    @staticmethod
    def _format_delta(delta: int | None) -> str:
        if delta is None or delta == 0:
            return ""
        sign = "+" if delta > 0 else ""
        return f" [{sign}{delta}% 7d]"

    def handle_item_done(self, snap: ServerHealthSnapshot) -> None:
        self.snapshots.append(snap)
        if self.db is not None:
            self._deltas = self.db.get_health_deltas(days=7)
        t = self._current_thresholds()
        health_lbl, severity = classify_health_snapshot(snap, thresholds=t)
        tag_map = {"offline": "error", "critical": "error", "warning": "updates", "healthy": "uptodate"}
        tag = tag_map.get(severity, "uptodate")
        if not snap.success:
            values = (
                snap.alias,
                health_lbl,
                snap.error_message or "Error",
                "-",
                "-",
                "-",
                "-",
                "-",
                snap.ssl_summary or "-",
                snap.checked_at,
            )
        else:
            disk_delta, mem_delta = self._deltas.get(snap.alias, (None, None))
            disk_str = (
                f"{snap.disk_used_pct}% ({snap.disk_free}){self._format_delta(disk_delta)}"
                if snap.disk_used_pct >= 0
                else (snap.disk_free or "-")
            )
            mem_str = (
                f"{snap.mem_used_pct}% ({snap.mem_summary}){self._format_delta(mem_delta)}"
                if snap.mem_used_pct >= 0
                else (snap.mem_summary or "-")
            )
            values = (
                snap.alias,
                health_lbl,
                snap.os_name or "-",
                snap.kernel or "-",
                snap.uptime or "-",
                disk_str,
                mem_str,
                snap.load_avg or "-",
                snap.ssl_summary or "-",
                snap.checked_at,
            )
        if self.tree.exists(snap.alias):
            self.tree.item(snap.alias, values=values, tags=(tag,))

    def handle_all_done(self, snaps: list[ServerHealthSnapshot], total: int) -> None:
        t = self._current_thresholds()
        online = sum(1 for s in snaps if s.success)
        alerts = sum(1 for s in snaps if is_health_alert(s, thresholds=t))
        summary = f"Health scan complete: {online}/{total} online | {alerts} warning/offline"
        if alerts > 0:
            self._set_banner(summary, BG_WARNING, FG_WARNING, ACCENT_WARNING)
        else:
            self._set_banner(summary, BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
        self._set_running(False)

    def _on_export_csv(self) -> None:
        if not self.snapshots:
            messagebox.showinfo("No Inventory Data", "Run 'Scan Health Now' first.", parent=self.root)
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = filedialog.asksaveasfilename(
            title="Export Health Inventory CSV",
            initialfile=f"server-health-{stamp}.csv",
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv")],
            parent=self.root,
        )
        if not dest:
            return
        with Path(dest).open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "alias",
                    "success",
                    "os_name",
                    "kernel",
                    "uptime",
                    "disk_used_pct",
                    "disk_free",
                    "mem_used_pct",
                    "mem_summary",
                    "load_avg",
                    "ssl_min_days",
                    "ssl_summary",
                    "checked_at",
                    "error_message",
                ]
            )
            for s in self.snapshots:
                row = [
                    s.alias,
                    int(s.success),
                    s.os_name,
                    s.kernel,
                    s.uptime,
                    s.disk_used_pct,
                    s.disk_free,
                    s.mem_used_pct,
                    s.mem_summary,
                    s.load_avg,
                    "" if s.ssl_min_days is None else s.ssl_min_days,
                    s.ssl_summary,
                    s.checked_at,
                    s.error_message,
                ]
                writer.writerow([sanitize_csv_cell(v) for v in row])
        self._set_banner(f"Exported health inventory to {Path(dest).name}.", BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
