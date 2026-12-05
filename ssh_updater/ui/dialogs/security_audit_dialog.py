"""Modal dialog displaying parallel read-only security posture audits across servers."""

from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from ssh_updater.application.batch_runner import run_security_audit_sweep
from ssh_updater.domain.models import ServerTarget
from ssh_updater.domain.security_audit import ServerSecurityAudit
from ssh_updater.infrastructure.log_exporters import sanitize_csv_cell
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner
from ssh_updater.ui.dialogs.common import center_dialog
from ssh_updater.ui.theme import (
    BG_CANVAS,
    BG_SURFACE,
    BG_TERMINAL,
    BORDER,
    FG_ERROR,
    FG_INFO,
    FG_PRIMARY,
    FG_SUCCESS,
    FG_WARNING,
    FONT_SECTION,
    FONT_SMALL,
    apply_dark_titlebar,
    make_button,
)
from ssh_updater.ui.views import configure_tree_tags


class SecurityAuditDialog(tk.Toplevel):
    """Run read-only firewall, sshd_config, fail2ban, and open-port checks across servers."""

    def __init__(
        self,
        parent: tk.Tk,
        targets: list[ServerTarget],
        runner: SshAliasRunner,
        workers: int = 3,
    ) -> None:
        super().__init__(parent)
        self.targets = targets
        self.runner = runner
        self.workers = workers
        self._cancel_event = threading.Event()
        self._queue: queue.Queue = queue.Queue()
        self._after_id: str | None = None
        self._busy = False
        self.audits: list[ServerSecurityAudit] = []

        self.var_status = tk.StringVar(value=f"Auditing {len(targets)} server(s)...")

        self.title("Security Posture Audit")
        self.geometry("980x560")
        self.minsize(780, 440)
        self.configure(bg=BG_SURFACE)
        self.transient(parent)
        self.grab_set()

        self._build_dialog()
        apply_dark_titlebar(self)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Escape>", lambda _e: self._on_close())
        center_dialog(self, parent)

        self._poll_queue()
        self._on_scan()

    def _build_dialog(self) -> None:
        body = tk.Frame(self, bg=BG_SURFACE, padx=18, pady=14)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(2, weight=1)

        hdr = tk.Frame(body, bg=BG_SURFACE)
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        tk.Label(
            hdr,
            text="Fleet Security Posture Audit (Read-Only)",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
        ).pack(side="left")

        self.btn_scan = make_button(hdr, "Re-Scan", self._on_scan, variant="primary", padx=12, pady=4)
        self.btn_scan.pack(side="right")
        make_button(hdr, "Export CSV", self._on_export_csv, variant="secondary", padx=12, pady=4).pack(
            side="right", padx=(0, 8)
        )

        self.lbl_status = tk.Label(
            body,
            textvariable=self.var_status,
            bg=BG_CANVAS,
            fg=FG_INFO,
            font=FONT_SMALL,
            anchor="w",
            padx=10,
            pady=6,
        )
        self.lbl_status.grid(row=1, column=0, sticky="ew", pady=(0, 10))

        wrap = tk.Frame(body, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        wrap.grid(row=2, column=0, sticky="nsew", pady=(0, 10))
        wrap.grid_rowconfigure(0, weight=1)
        wrap.grid_columnconfigure(0, weight=1)

        cols = ("alias", "risk", "firewall", "root_ssh", "pass_auth", "fail2ban", "failed_logins", "ports", "findings")
        self.tree = ttk.Treeview(
            wrap,
            columns=cols,
            show="headings",
            style="Modern.Treeview",
            selectmode="browse",
        )
        specs = [
            ("alias", "Alias", 110, 80, "w", False),
            ("risk", "Risk", 75, 65, "center", False),
            ("firewall", "Firewall", 105, 80, "w", False),
            ("root_ssh", "Root SSH", 85, 70, "center", False),
            ("pass_auth", "Pass Auth", 85, 70, "center", False),
            ("fail2ban", "Fail2ban", 90, 75, "center", False),
            ("failed_logins", "Failed Logins", 95, 75, "center", False),
            ("ports", "Open Ports", 130, 90, "w", True),
            ("findings", "Findings", 180, 120, "w", True),
        ]
        for cid, text, width, minw, anchor, stretch in specs:
            self.tree.heading(cid, text=text, anchor=anchor)
            self.tree.column(cid, width=width, minwidth=minw, anchor=anchor, stretch=stretch)
        configure_tree_tags(self.tree)
        self.tree.grid(row=0, column=0, sticky="nsew")

        scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview, style="Vertical.TScrollbar")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)

        footer = tk.Frame(body, bg=BG_SURFACE)
        footer.grid(row=3, column=0, sticky="ew")
        make_button(footer, "Close", self._on_close, variant="secondary", padx=14, pady=5).pack(side="right")

    def _on_scan(self) -> None:
        if self._busy:
            return
        self.audits.clear()
        for item in self.tree.get_children():
            self.tree.delete(item)
        for t in self.targets:
            self.tree.insert(
                "",
                tk.END,
                iid=t.alias,
                values=(t.alias, "Scanning...", "-", "-", "-", "-", "-", "-", "-"),
                tags=("running",),
            )

        self._cancel_event.clear()
        self._busy = True
        self.btn_scan.configure(state="disabled")
        self.var_status.set(f"Running security audit across {len(self.targets)} server(s)...")
        self.lbl_status.configure(fg=FG_INFO)

        def worker() -> None:
            results = run_security_audit_sweep(
                targets=self.targets,
                runner=self.runner,
                workers=self.workers,
                cancel_event=self._cancel_event,
                on_server_done=lambda a: self._queue.put(("item_done", a)),
            )
            self._queue.put(("all_done", results))

        threading.Thread(target=worker, daemon=True).start()

    def _on_export_csv(self) -> None:
        if not self.audits:
            messagebox.showinfo("No Audit Data", "Wait for the security audit to complete first.", parent=self)
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = filedialog.asksaveasfilename(
            title="Export Security Audit CSV",
            initialfile=f"security-audit-{stamp}.csv",
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv")],
            parent=self,
        )
        if not dest:
            return
        with Path(dest).open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "alias",
                    "success",
                    "risk_level",
                    "firewall",
                    "permit_root_login",
                    "password_auth",
                    "fail2ban",
                    "failed_logins",
                    "open_ports",
                    "findings",
                    "checked_at",
                    "error_message",
                ]
            )
            for a in self.audits:
                row = [
                    a.alias,
                    int(a.success),
                    a.risk_level,
                    a.firewall,
                    a.permit_root_login,
                    a.password_auth,
                    a.fail2ban,
                    a.failed_logins,
                    ",".join(a.open_ports),
                    "; ".join(a.findings),
                    a.checked_at,
                    a.error_message,
                ]
                writer.writerow([sanitize_csv_cell(v) for v in row])
        self.var_status.set(f"Exported audit CSV to {Path(dest).name}.")
        self.lbl_status.configure(fg=FG_SUCCESS)

    def _poll_queue(self) -> None:
        try:
            while True:
                item = self._queue.get_nowait()
                kind = item[0]
                if kind == "item_done":
                    a: ServerSecurityAudit = item[1]
                    self.audits.append(a)
                    if self.tree.exists(a.alias):
                        if not a.success:
                            self.tree.item(
                                a.alias,
                                values=(a.alias, "Offline", "-", "-", "-", "-", "-", "-", a.error_message),
                                tags=("error",),
                            )
                        else:
                            tag = {"high": "error", "medium": "updates", "low": "uptodate"}.get(
                                a.risk_level, "pending"
                            )
                            fl_str = str(a.failed_logins) if a.failed_logins >= 0 else "N/A"
                            ports_str = ", ".join(a.open_ports) if a.open_ports else "-"
                            findings_str = "; ".join(a.findings) if a.findings else "No major issues"
                            self.tree.item(
                                a.alias,
                                values=(
                                    a.alias,
                                    a.risk_level.upper(),
                                    a.firewall,
                                    a.permit_root_login,
                                    a.password_auth,
                                    a.fail2ban,
                                    fl_str,
                                    ports_str,
                                    findings_str,
                                ),
                                tags=(tag,),
                            )
                elif kind == "all_done":
                    results: list[ServerSecurityAudit] = item[1]
                    self._busy = False
                    self.btn_scan.configure(state="normal")
                    high = sum(1 for r in results if r.success and r.risk_level == "high")
                    med = sum(1 for r in results if r.success and r.risk_level == "medium")
                    offline = sum(1 for r in results if not r.success)
                    self.var_status.set(
                        f"Audit complete: {len(results)} server(s) | High: {high} | Medium: {med} | Offline: {offline}"
                    )
                    self.lbl_status.configure(
                        fg=FG_ERROR if (high or offline) else (FG_WARNING if med else FG_SUCCESS)
                    )
        except queue.Empty:
            pass
        self._after_id = self.after(50, self._poll_queue)

    def _on_close(self) -> None:
        self._cancel_event.set()
        if self._after_id is not None:
            try:
                self.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        self.destroy()
