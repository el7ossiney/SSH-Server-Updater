"""Modal dialog for inspecting systemd services, viewing journalctl logs, and restarting services."""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from ssh_updater.domain.models import ServerTarget
from ssh_updater.domain.services import (
    SENSITIVE_SERVICES,
    ServicesSnapshot,
    validate_service_name,
)
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner
from ssh_updater.ui.dialogs.common import center_dialog
from ssh_updater.ui.theme import (
    BG_CANVAS,
    BG_SURFACE,
    BG_TERMINAL,
    BORDER,
    FG_ERROR,
    FG_INFO,
    FG_MUTED,
    FG_PRIMARY,
    FG_SUCCESS,
    FG_WARNING,
    FONT_MONO,
    FONT_SECTION,
    FONT_SMALL,
    apply_dark_titlebar,
    make_button,
    make_entry,
)
from ssh_updater.ui.views import configure_tree_tags


class ServicesDialog(tk.Toplevel):
    """Inspect systemd services, view last 50 journalctl lines, and restart services safely."""

    def __init__(self, parent: tk.Tk, target: ServerTarget, runner: SshAliasRunner) -> None:
        super().__init__(parent)
        self.target = target
        self.runner = runner
        self._cancel_event = threading.Event()
        self._queue: queue.Queue = queue.Queue()
        self._after_id: str | None = None
        self._busy = False

        self.var_status = tk.StringVar(value=f"Loading services on '{target.alias}'...")
        self.var_custom_service = tk.StringVar(value="")

        self.title(f"Services Monitor — {target.alias}")
        self.geometry("760x600")
        self.minsize(640, 500)
        self.configure(bg=BG_SURFACE)
        self.transient(parent)
        self.grab_set()

        self._build_dialog()
        apply_dark_titlebar(self)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Escape>", lambda _e: self._on_close())
        center_dialog(self, parent)

        self._poll_queue()
        self._on_refresh()

    def _build_dialog(self) -> None:
        body = tk.Frame(self, bg=BG_SURFACE, padx=18, pady=14)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(2, weight=1)
        body.grid_rowconfigure(4, weight=1)

        hdr = tk.Frame(body, bg=BG_SURFACE)
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        tk.Label(
            hdr,
            text=f"Services on {self.target.alias}",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
        ).pack(side="left")

        self.btn_refresh = make_button(hdr, "Refresh", self._on_refresh, variant="primary", padx=12, pady=4)
        self.btn_refresh.pack(side="right")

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

        tree_wrap = tk.Frame(body, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        tree_wrap.grid(row=2, column=0, sticky="nsew", pady=(0, 10))
        tree_wrap.grid_rowconfigure(0, weight=1)
        tree_wrap.grid_columnconfigure(0, weight=1)

        self.tree = ttk.Treeview(
            tree_wrap,
            columns=("service", "state", "substate"),
            show="headings",
            style="Modern.Treeview",
            selectmode="browse",
        )
        self.tree.heading("service", text="Service", anchor="w")
        self.tree.heading("state", text="Active State", anchor="center")
        self.tree.heading("substate", text="Sub-State", anchor="w")
        self.tree.column("service", width=220, minwidth=140, anchor="w", stretch=True)
        self.tree.column("state", width=130, minwidth=100, anchor="center", stretch=False)
        self.tree.column("substate", width=180, minwidth=110, anchor="w", stretch=True)
        configure_tree_tags(self.tree)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        tscroll = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview, style="Vertical.TScrollbar")
        tscroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=tscroll.set)

        actions = tk.Frame(body, bg=BG_SURFACE)
        actions.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        tk.Label(actions, text="Service:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.entry_service = make_entry(actions, self.var_custom_service, width=22)
        self.entry_service.pack(side="left", ipady=3, padx=(0, 10))

        self.btn_logs = make_button(
            actions, "View Logs (50 lines)", self._on_view_logs, variant="secondary", padx=12, pady=4
        )
        self.btn_logs.pack(side="left", padx=(0, 8))

        self.btn_restart = make_button(
            actions, "Restart Service", self._on_restart_service, variant="danger", padx=12, pady=4
        )
        self.btn_restart.pack(side="left")

        make_button(actions, "Copy Logs", self._on_copy_logs, variant="ghost", padx=10, pady=4).pack(
            side="right"
        )

        log_wrap = tk.Frame(body, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        log_wrap.grid(row=4, column=0, sticky="nsew", pady=(0, 10))
        log_wrap.grid_rowconfigure(0, weight=1)
        log_wrap.grid_columnconfigure(0, weight=1)

        self.log_text = tk.Text(
            log_wrap,
            bg=BG_TERMINAL,
            fg="#e2e8f0",
            font=FONT_MONO,
            wrap="word",
            state="disabled",
            borderwidth=0,
            highlightthickness=0,
            padx=10,
            pady=8,
            height=9,
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")

        lscroll = ttk.Scrollbar(log_wrap, orient="vertical", command=self.log_text.yview, style="Vertical.TScrollbar")
        lscroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=lscroll.set)

        footer = tk.Frame(body, bg=BG_SURFACE)
        footer.grid(row=5, column=0, sticky="ew")
        make_button(footer, "Close", self._on_close, variant="secondary", padx=14, pady=5).pack(side="right")

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        self.btn_refresh.configure(state=state)
        self.btn_logs.configure(state=state)
        self.btn_restart.configure(state=state)

    def _set_log_output(self, text: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", tk.END)
        self.log_text.insert("1.0", text)
        self.log_text.configure(state="disabled")

    def _on_tree_select(self, _event: object = None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        values = self.tree.item(sel[0], "values")
        if values:
            self.var_custom_service.set(str(values[0]))

    def _selected_service_name(self) -> str | None:
        raw = self.var_custom_service.get().strip()
        if not raw:
            messagebox.showinfo("Select Service", "Select a service row or type a service name.", parent=self)
            return None
        try:
            return validate_service_name(raw)
        except ValueError as exc:
            messagebox.showerror("Invalid Service Name", str(exc), parent=self)
            return None

    def _on_refresh(self) -> None:
        if self._busy:
            return
        self._set_busy(True)
        self.var_status.set(f"Inspecting services on '{self.target.alias}'...")
        self.lbl_status.configure(fg=FG_INFO)

        def worker() -> None:
            snap = self.runner.inspect_services(self.target, self._cancel_event)
            self._queue.put(("inspect_done", snap))

        threading.Thread(target=worker, daemon=True).start()

    def _on_view_logs(self) -> None:
        if self._busy:
            return
        svc = self._selected_service_name()
        if not svc:
            return
        self._set_busy(True)
        self.var_status.set(f"Fetching last 50 journalctl lines for '{svc}'...")
        self.lbl_status.configure(fg=FG_INFO)

        def worker() -> None:
            ok, output = self.runner.fetch_service_logs(self.target, svc, self._cancel_event, lines=50)
            self._queue.put(("logs_done", svc, ok, output))

        threading.Thread(target=worker, daemon=True).start()

    def _on_restart_service(self) -> None:
        if self._busy:
            return
        svc = self._selected_service_name()
        if not svc:
            return
        base_name = svc.removesuffix(".service")
        extra = ""
        if base_name in SENSITIVE_SERVICES:
            extra = (
                "\n\nWARNING: Restarting a critical network/SSH service may temporarily "
                "or permanently disconnect this session!"
            )
        confirmed = messagebox.askyesno(
            "Confirm Service Restart",
            f"Restart service '{svc}' on '{self.target.alias}'?{extra}",
            parent=self,
        )
        if not confirmed:
            return

        self._set_busy(True)
        self.var_status.set(f"Restarting '{svc}' on '{self.target.alias}'...")
        self.lbl_status.configure(fg=FG_WARNING)

        def worker() -> None:
            ok, msg = self.runner.restart_service(self.target, svc, self._cancel_event)
            self._queue.put(("restart_done", svc, ok, msg))

        threading.Thread(target=worker, daemon=True).start()

    def _on_copy_logs(self) -> None:
        content = self.log_text.get("1.0", tk.END).strip()
        if not content:
            return
        self.clipboard_clear()
        self.clipboard_append(content)
        self.var_status.set("Copied service logs to clipboard.")
        self.lbl_status.configure(fg=FG_SUCCESS)

    def _apply_snapshot(self, snap: ServicesSnapshot) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        if not snap.success:
            self.var_status.set(snap.error_message or "Failed to inspect services.")
            self.lbl_status.configure(fg=FG_ERROR)
            return
        if not snap.systemd_available:
            self.var_status.set("systemd (systemctl) not found on this server (e.g. Alpine/OpenRC).")
            self.lbl_status.configure(fg=FG_WARNING)
            return

        for svc in snap.services:
            if svc.active_state == "active":
                tag = "uptodate"
            elif svc.active_state in ("failed", "inactive", "dead"):
                tag = "error"
            else:
                tag = "updates"
            self.tree.insert("", tk.END, values=(svc.name, svc.active_state, svc.sub_state or "-"), tags=(tag,))

        for failed_unit in snap.failed_units:
            if not any(s.name == failed_unit for s in snap.services):
                self.tree.insert("", tk.END, values=(failed_unit, "failed", "systemd failed unit"), tags=("error",))

        if snap.failed_units:
            self.var_status.set(
                f"Found {len(snap.services)} monitored service(s) | Failed units: {', '.join(snap.failed_units)}"
            )
            self.lbl_status.configure(fg=FG_ERROR)
        else:
            self.var_status.set(f"Loaded {len(snap.services)} monitored service(s) | 0 failed systemd units.")
            self.lbl_status.configure(fg=FG_SUCCESS)

    def _poll_queue(self) -> None:
        try:
            while True:
                item = self._queue.get_nowait()
                kind = item[0]
                if kind == "inspect_done":
                    self._set_busy(False)
                    self._apply_snapshot(item[1])
                elif kind == "logs_done":
                    self._set_busy(False)
                    svc, ok, output = item[1], item[2], item[3]
                    if ok:
                        self.var_status.set(f"Showing last 50 journalctl lines for '{svc}'.")
                        self.lbl_status.configure(fg=FG_SUCCESS)
                        self._set_log_output(output)
                    else:
                        self.var_status.set(output)
                        self.lbl_status.configure(fg=FG_ERROR)
                elif kind == "restart_done":
                    self._set_busy(False)
                    _svc, ok, msg = item[1], item[2], item[3]
                    self.var_status.set(msg)
                    self.lbl_status.configure(fg=FG_SUCCESS if ok else FG_ERROR)
                    if ok:
                        self._on_refresh()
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
