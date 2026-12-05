"""Logs History view with package inspection, keyword search, and CSV/TXT/HTML export."""

from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Callable
import webbrowser

from ssh_updater.domain.package_diff import build_rollback_hint, format_package_diffs
from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.ui.theme import (
    ACCENT_INFO,
    ACCENT_SUCCESS,
    BG_CANVAS,
    BG_SURFACE,
    BG_SUCCESS,
    BG_TERMINAL,
    BORDER,
    FG_INFO,
    FG_MUTED,
    FG_PRIMARY,
    FG_SUCCESS,
    FONT_MONO,
    FONT_SECTION,
    FONT_SMALL,
    make_button,
    make_card,
    make_entry,
)
from ssh_updater.ui.views import configure_tree_tags, copy_text_widget


class HistoryView:
    """Manages run history table, package/log detail pane, filtering, and exports."""

    def __init__(
        self,
        parent: tk.Frame,
        root: tk.Tk,
        db: DatabaseStore,
        set_banner: Callable[[str, str, str, str], None],
    ) -> None:
        self.root = root
        self.db = db
        self._set_banner = set_banner

        self.var_filter = tk.StringVar(value="All")
        self.var_search = tk.StringVar(value="")
        self._current_rollback_hint = ""

        self._build(parent)

    def _build(self, parent: tk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        bar = make_card(parent, padx=14, pady=10, bg=BG_SURFACE)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        tk.Label(bar, text="Server:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 8)
        )
        self.combo_filter = ttk.Combobox(
            bar,
            textvariable=self.var_filter,
            state="readonly",
            style="Modern.TCombobox",
            width=22,
            values=["All"],
        )
        self.combo_filter.pack(side="left", padx=(0, 8))
        self.combo_filter.bind("<<ComboboxSelected>>", lambda _e: self.refresh())

        make_button(bar, "Refresh", self.refresh, padx=12, pady=5).pack(side="left", padx=(0, 12))
        tk.Label(bar, text="Search:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.entry_search = make_entry(bar, self.var_search, width=22)
        self.entry_search.pack(side="left", ipady=3, padx=(0, 12))
        self.entry_search.bind("<KeyRelease>", lambda _e: self.refresh())

        make_button(bar, "Export CSV", lambda: self._on_export_logs("csv"), padx=12, pady=5).pack(
            side="left", padx=(0, 6)
        )
        make_button(bar, "Export TXT", lambda: self._on_export_logs("txt"), padx=12, pady=5).pack(
            side="left", padx=(0, 6)
        )
        make_button(bar, "Export HTML", lambda: self._on_export_logs("html"), padx=12, pady=5).pack(
            side="left"
        )
        make_button(bar, "Clean Old Logs...", self._on_clean_old_logs, padx=12, pady=5).pack(
            side="right"
        )

        paned = tk.PanedWindow(
            parent,
            orient="vertical",
            bg=BG_CANVAS,
            sashwidth=7,
            sashrelief="flat",
            bd=0,
        )
        paned.grid(row=1, column=0, sticky="nsew")

        hist_card = make_card(paned, padx=12, pady=10, bg=BG_SURFACE)
        hist_card.grid_rowconfigure(0, weight=1)
        hist_card.grid_columnconfigure(0, weight=1)

        hist_wrap = tk.Frame(hist_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        hist_wrap.grid(row=0, column=0, sticky="nsew")
        hist_wrap.grid_rowconfigure(0, weight=1)
        hist_wrap.grid_columnconfigure(0, weight=1)

        hcols = ("time", "alias", "action", "status", "updates", "packages", "reboot", "duration")
        self.tree = ttk.Treeview(
            hist_wrap,
            columns=hcols,
            show="headings",
            style="Modern.Treeview",
            selectmode="browse",
        )
        hheadings = [
            ("time", "Time", 145, 125, "w", False),
            ("alias", "Alias", 130, 95, "w", False),
            ("action", "Action", 75, 65, "center", False),
            ("status", "Status", 145, 110, "w", False),
            ("updates", "Updates", 75, 65, "w", False),
            ("packages", "Packages", 210, 120, "w", True),
            ("reboot", "Reboot", 160, 110, "w", True),
            ("duration", "Duration", 80, 65, "e", False),
        ]
        for col_id, text, width, minw, anchor, stretch in hheadings:
            self.tree.heading(col_id, text=text, anchor=anchor)
            self.tree.column(col_id, width=width, minwidth=minw, anchor=anchor, stretch=stretch)

        configure_tree_tags(self.tree)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", self.on_select_row)

        hscroll = ttk.Scrollbar(hist_wrap, orient="vertical", command=self.tree.yview, style="Vertical.TScrollbar")
        hscroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=hscroll.set)

        detail_card = make_card(paned, padx=12, pady=10, bg=BG_SURFACE)
        detail_card.grid_rowconfigure(1, weight=1)
        detail_card.grid_columnconfigure(0, weight=1)

        dhdr = tk.Frame(detail_card, bg=BG_SURFACE)
        dhdr.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        tk.Label(dhdr, text="Saved Run Log Detail", bg=BG_SURFACE, fg=FG_PRIMARY, font=FONT_SECTION).pack(
            side="left"
        )
        make_button(
            dhdr,
            "Copy",
            lambda: copy_text_widget(self.root, self.detail_text, self._set_banner),
            variant="ghost",
            padx=10,
            pady=3,
        ).pack(side="right")
        self.btn_copy_rollback = make_button(
            dhdr,
            "Copy Rollback Hint",
            self._on_copy_rollback_hint,
            variant="ghost",
            padx=10,
            pady=3,
        )
        self.btn_copy_rollback.configure(state="disabled")
        self.btn_copy_rollback.pack(side="right", padx=(0, 6))

        detail_wrap = tk.Frame(detail_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        detail_wrap.grid(row=1, column=0, sticky="nsew")
        detail_wrap.grid_rowconfigure(0, weight=1)
        detail_wrap.grid_columnconfigure(0, weight=1)

        self.detail_text = tk.Text(
            detail_wrap,
            bg=BG_TERMINAL,
            fg="#e2e8f0",
            font=FONT_MONO,
            wrap="word",
            state="disabled",
            borderwidth=0,
            highlightthickness=0,
            padx=10,
            pady=8,
        )
        self.detail_text.grid(row=0, column=0, sticky="nsew")

        dscroll = ttk.Scrollbar(
            detail_wrap,
            orient="vertical",
            command=self.detail_text.yview,
            style="Vertical.TScrollbar",
        )
        dscroll.grid(row=0, column=1, sticky="ns")
        self.detail_text.configure(yscrollcommand=dscroll.set)

        paned.add(hist_card, minsize=180, stretch="always")
        paned.add(detail_card, minsize=180, stretch="always")

    def refresh(self) -> None:
        aliases = ["All", *self.db.list_logged_aliases()]
        self.combo_filter.configure(values=aliases)
        selected_filter = self.var_filter.get()
        if selected_filter not in aliases:
            selected_filter = "All"
            self.var_filter.set("All")

        alias_arg = None if selected_filter == "All" else selected_filter
        search_q = self.var_search.get().strip().lower()
        entries = self.db.list_recent_logs(alias=alias_arg, limit=200)

        for item_id in self.tree.get_children():
            self.tree.delete(item_id)

        for entry in entries:
            if search_q:
                haystack = " ".join(
                    [
                        entry.alias,
                        entry.action,
                        entry.status,
                        entry.error_message,
                        *entry.packages,
                        *entry.reboot_packages,
                    ]
                ).lower()
                if search_q not in haystack:
                    continue

            if entry.reboot_required:
                pkgs = ", ".join(entry.reboot_packages)
                reboot_text = f"YES ({pkgs})" if pkgs else "YES"
                tag = "reboot"
            elif entry.status == "cancelled":
                reboot_text = "-"
                tag = "cancelled"
            elif not entry.success:
                reboot_text = "-"
                tag = "error"
            elif entry.upgraded:
                reboot_text = "No"
                tag = "upgraded"
            elif entry.status == "updates_available":
                reboot_text = "No"
                tag = "updates"
            else:
                reboot_text = "No"
                tag = "uptodate"

            updates_text = "-" if entry.action == "reboot" else str(entry.updates_found)
            if entry.packages:
                formatted_pkgs = format_package_diffs(entry.packages, entry.distro)
                pkg_preview = ", ".join(formatted_pkgs[:2])
                if len(formatted_pkgs) > 2:
                    pkg_preview += f" (+{len(formatted_pkgs) - 2} more)"
            else:
                pkg_preview = "-"
            self.tree.insert(
                "",
                tk.END,
                iid=str(entry.id),
                values=(
                    entry.started_at,
                    entry.alias,
                    entry.action,
                    entry.status,
                    updates_text,
                    pkg_preview,
                    reboot_text,
                    f"{entry.duration_sec:.1f}s",
                ),
                tags=(tag,),
            )

    def on_select_row(self, _event=None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        try:
            log_id = int(sel[0])
        except ValueError:
            return

        entry = self.db.get_log_by_id(log_id)
        if entry is None:
            return

        header_lines = [
            f"Run #{entry.id} | Batch: {entry.batch_id} | Alias: {entry.alias} | Action: {entry.action}",
            f"Started: {entry.started_at} | Finished: {entry.finished_at} | Duration: {entry.duration_sec:.2f}s",
            f"Status: {entry.status} | Updates Found: {entry.updates_found} | Reboot Required: {'YES' if entry.reboot_required else 'No'}",
        ]
        if entry.reboot_packages:
            header_lines.append(f"Reboot Packages: {', '.join(entry.reboot_packages)}")
        if entry.error_message:
            header_lines.append(f"Error: {entry.error_message}")
        rollback_hint = ""
        if entry.packages:
            formatted_pkgs = format_package_diffs(entry.packages, entry.distro)
            header_lines.append(f"Package Changes ({len(formatted_pkgs)}):")
            for pkg_line in formatted_pkgs:
                header_lines.append(f"  - {pkg_line}")
            if entry.upgraded:
                rollback_hint = build_rollback_hint(entry.distro, entry.packages)
                if rollback_hint:
                    header_lines.append("")
                    header_lines.append("Rollback Hint (best-effort):")
                    header_lines.extend(f"  {ln}" for ln in rollback_hint.splitlines())

        self._current_rollback_hint = rollback_hint
        self.btn_copy_rollback.configure(state="normal" if rollback_hint else "disabled")
        header_lines.append("-" * 72)
        full_text = "\n".join(header_lines) + "\n" + (entry.output_log or "(no output captured)")

        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", tk.END)
        self.detail_text.insert("1.0", full_text)
        self.detail_text.configure(state="disabled")

    def _on_copy_rollback_hint(self) -> None:
        if not self._current_rollback_hint:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self._current_rollback_hint)
        self._set_banner("Copied best-effort rollback command hint to clipboard.", BG_SURFACE, FG_INFO, ACCENT_INFO)

    def _on_export_logs(self, fmt: str) -> None:
        selected_filter = self.var_filter.get()
        alias_arg = None if selected_filter == "All" else selected_filter
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        ext = f".{fmt}"
        default_name = f"ssh-updater-logs-{stamp}{ext}"
        filetypes_map = {
            "csv": [("CSV files", "*.csv")],
            "txt": [("Text files", "*.txt")],
            "html": [("HTML report", "*.html")],
        }
        dest = filedialog.asksaveasfilename(
            title=f"Export Logs as {fmt.upper()}",
            initialfile=default_name,
            defaultextension=ext,
            filetypes=filetypes_map[fmt],
            parent=self.root,
        )
        if not dest:
            return

        try:
            if fmt == "csv":
                count = self.db.export_logs_csv(Path(dest), alias=alias_arg)
            elif fmt == "html":
                count = self.db.export_logs_html(Path(dest), alias=alias_arg)
            else:
                count = self.db.export_logs_txt(Path(dest), alias=alias_arg)
            self._set_banner(
                f"Exported {count} log record(s) to {Path(dest).name}.",
                BG_SUCCESS,
                FG_SUCCESS,
                ACCENT_SUCCESS,
            )
            if fmt == "html" and messagebox.askyesno(
                "HTML Report Saved",
                f"Saved HTML report ({count} run(s)) to:\n{dest}\n\nOpen in browser now?",
                parent=self.root,
            ):
                webbrowser.open(Path(dest).resolve().as_uri())
        except Exception as exc:
            messagebox.showerror("Export Failed", str(exc))

    def _on_clean_old_logs(self) -> None:
        days = simpledialog.askinteger(
            "Clean Old Logs",
            "Delete run logs older than how many days?",
            initialvalue=30,
            minvalue=0,
            maxvalue=3650,
            parent=self.root,
        )
        if days is None:
            return
        if not messagebox.askyesno(
            "Confirm Log Cleanup",
            f"Permanently delete all run logs older than {days} day(s)?",
            parent=self.root,
        ):
            return
        try:
            deleted = self.db.prune_logs_older_than(days)
            self.refresh()
            self._set_banner(
                f"Deleted {deleted} log record(s) older than {days} day(s).",
                BG_SURFACE,
                FG_INFO,
                ACCENT_INFO,
            )
        except Exception as exc:
            messagebox.showerror("Cleanup Failed", str(exc))
