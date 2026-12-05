"""Health & Inventory view for parallel OS, disk, memory, and load snapshots."""

import csv
from datetime import datetime
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Callable

from ssh_updater.application.batch_runner import run_health_sweep
from ssh_updater.domain.models import ServerHealthSnapshot, ServerTarget
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner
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
from ssh_updater.ui.views import configure_tree_tags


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
    ) -> None:
        self.root = root
        self.runner = runner
        self.ui_queue = ui_queue
        self.cancel_event = cancel_event
        self.var_parallel = var_parallel
        self._get_selected_servers = get_selected_servers
        self._get_enabled_targets = get_enabled_targets
        self._is_running = is_running
        self._set_running = set_running
        self._set_banner = set_banner

        self.snapshots: list[ServerHealthSnapshot] = []
        self._build(parent)

    def _build(self, parent: tk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        bar = make_card(parent, padx=14, pady=10, bg=BG_SURFACE)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        self.btn_scan = make_button(
            bar, "Scan Health Now", self._on_scan_health, variant="primary", padx=14, pady=6
        )
        self.btn_scan.pack(side="left", padx=(0, 8))

        make_button(bar, "Export Inventory CSV", self._on_export_csv, padx=12, pady=6).pack(side="left")
        tk.Label(
            bar,
            text="Thresholds: Warning (Disk >= 85% / RAM >= 90%) | Critical (Disk >= 95% / RAM >= 95%)",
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

        hcols = ("alias", "status", "os", "kernel", "uptime", "disk", "memory", "load", "checked")
        self.tree = ttk.Treeview(
            wrap,
            columns=hcols,
            show="headings",
            style="Modern.Treeview",
            selectmode="browse",
        )
        hheadings = [
            ("alias", "Alias", 120, 90, "w", False),
            ("status", "Health", 85, 70, "center", False),
            ("os", "OS", 170, 110, "w", True),
            ("kernel", "Kernel", 130, 90, "w", False),
            ("uptime", "Uptime", 145, 100, "w", True),
            ("disk", "Disk /", 110, 85, "w", False),
            ("memory", "Memory", 135, 100, "w", False),
            ("load", "Load Avg", 125, 95, "w", False),
            ("checked", "Checked At", 140, 110, "w", False),
        ]
        for col_id, text, width, minw, anchor, stretch in hheadings:
            self.tree.heading(col_id, text=text, anchor=anchor)
            self.tree.column(col_id, width=width, minwidth=minw, anchor=anchor, stretch=stretch)

        configure_tree_tags(self.tree)
        self.tree.grid(row=0, column=0, sticky="nsew")

        scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview, style="Vertical.TScrollbar")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)

    def refresh_buttons(self, running: bool) -> None:
        self.btn_scan.configure(state="disabled" if running else "normal")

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
                values=(srv.alias, "Scanning...", "-", "-", "-", "-", "-", "-", "-"),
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
            )
            self.ui_queue.put(("health_all_done", snaps, len(targets)))

        threading.Thread(target=worker, daemon=True).start()

    def handle_item_done(self, snap: ServerHealthSnapshot) -> None:
        self.snapshots.append(snap)
        if not snap.success:
            values = (snap.alias, "Offline", snap.error_message or "Error", "-", "-", "-", "-", "-", snap.checked_at)
            tag = "error"
        else:
            disk_str = f"{snap.disk_used_pct}% ({snap.disk_free})" if snap.disk_used_pct >= 0 else (snap.disk_free or "-")
            mem_str = f"{snap.mem_used_pct}% ({snap.mem_summary})" if snap.mem_used_pct >= 0 else (snap.mem_summary or "-")
            if snap.disk_used_pct >= 95 or snap.mem_used_pct >= 95:
                health_lbl, tag = "Critical", "error"
            elif snap.disk_used_pct >= 85 or snap.mem_used_pct >= 90:
                health_lbl, tag = "Warning", "updates"
            else:
                health_lbl, tag = "Healthy", "uptodate"
            values = (
                snap.alias,
                health_lbl,
                snap.os_name or "-",
                snap.kernel or "-",
                snap.uptime or "-",
                disk_str,
                mem_str,
                snap.load_avg or "-",
                snap.checked_at,
            )
        if self.tree.exists(snap.alias):
            self.tree.item(snap.alias, values=values, tags=(tag,))

    def handle_all_done(self, snaps: list[ServerHealthSnapshot], total: int) -> None:
        online = sum(1 for s in snaps if s.success)
        alerts = sum(1 for s in snaps if not s.success or s.disk_used_pct >= 85 or s.mem_used_pct >= 90)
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
                    "checked_at",
                    "error_message",
                ]
            )
            for s in self.snapshots:
                writer.writerow(
                    [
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
                        s.checked_at,
                        s.error_message,
                    ]
                )
        self._set_banner(f"Exported health inventory to {Path(dest).name}.", BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
