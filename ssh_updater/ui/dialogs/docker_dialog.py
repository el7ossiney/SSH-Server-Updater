"""Modal dialog for inspecting Docker containers, viewing logs, and restarting containers."""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from ssh_updater.domain.docker import DockerSnapshot, validate_container_name
from ssh_updater.domain.models import ServerTarget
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


class DockerDialog(tk.Toplevel):
    """Inspect Docker containers, view last 50 log lines, and restart containers safely."""

    def __init__(self, parent: tk.Tk, target: ServerTarget, runner: SshAliasRunner) -> None:
        super().__init__(parent)
        self.target = target
        self.runner = runner
        self._cancel_event = threading.Event()
        self._queue: queue.Queue = queue.Queue()
        self._after_id: str | None = None
        self._busy = False

        self.var_status = tk.StringVar(value=f"Loading Docker containers on '{target.alias}'...")
        self.var_container = tk.StringVar(value="")

        self.title(f"Docker Monitor — {target.alias}")
        self.geometry("820x600")
        self.minsize(680, 500)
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
            text=f"Docker Containers on {self.target.alias}",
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
            columns=("name", "image", "state", "status"),
            show="headings",
            style="Modern.Treeview",
            selectmode="browse",
        )
        self.tree.heading("name", text="Container", anchor="w")
        self.tree.heading("image", text="Image", anchor="w")
        self.tree.heading("state", text="State", anchor="center")
        self.tree.heading("status", text="Status / Health", anchor="w")
        self.tree.column("name", width=180, minwidth=120, anchor="w", stretch=True)
        self.tree.column("image", width=210, minwidth=130, anchor="w", stretch=True)
        self.tree.column("state", width=100, minwidth=80, anchor="center", stretch=False)
        self.tree.column("status", width=230, minwidth=140, anchor="w", stretch=True)
        configure_tree_tags(self.tree)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        tscroll = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview, style="Vertical.TScrollbar")
        tscroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=tscroll.set)

        actions = tk.Frame(body, bg=BG_SURFACE)
        actions.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        tk.Label(actions, text="Container:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        make_entry(actions, self.var_container, width=22).pack(side="left", ipady=3, padx=(0, 10))

        self.btn_logs = make_button(
            actions, "View Logs (50 lines)", self._on_view_logs, variant="secondary", padx=12, pady=4
        )
        self.btn_logs.pack(side="left", padx=(0, 8))

        self.btn_restart = make_button(
            actions, "Restart Container", self._on_restart_container, variant="danger", padx=12, pady=4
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
            self.var_container.set(str(values[0]))

    def _selected_container_name(self) -> str | None:
        raw = self.var_container.get().strip()
        if not raw:
            messagebox.showinfo("Select Container", "Select a container row or enter a container name.", parent=self)
            return None
        try:
            return validate_container_name(raw)
        except ValueError as exc:
            messagebox.showerror("Invalid Container Name", str(exc), parent=self)
            return None

    def _on_refresh(self) -> None:
        if self._busy:
            return
        self._set_busy(True)
        self.var_status.set(f"Inspecting Docker containers on '{self.target.alias}'...")
        self.lbl_status.configure(fg=FG_INFO)

        def worker() -> None:
            snap = self.runner.inspect_docker(self.target, self._cancel_event)
            self._queue.put(("inspect_done", snap))

        threading.Thread(target=worker, daemon=True).start()

    def _on_view_logs(self) -> None:
        if self._busy:
            return
        cname = self._selected_container_name()
        if not cname:
            return
        self._set_busy(True)
        self.var_status.set(f"Fetching last 50 docker log lines for '{cname}'...")
        self.lbl_status.configure(fg=FG_INFO)

        def worker() -> None:
            ok, output = self.runner.fetch_docker_logs(self.target, cname, self._cancel_event, lines=50)
            self._queue.put(("logs_done", cname, ok, output))

        threading.Thread(target=worker, daemon=True).start()

    def _on_restart_container(self) -> None:
        if self._busy:
            return
        cname = self._selected_container_name()
        if not cname:
            return
        if not messagebox.askyesno(
            "Confirm Container Restart",
            f"Restart container '{cname}' on '{self.target.alias}'?",
            parent=self,
        ):
            return

        self._set_busy(True)
        self.var_status.set(f"Restarting container '{cname}'...")
        self.lbl_status.configure(fg=FG_WARNING)

        def worker() -> None:
            ok, msg = self.runner.restart_docker_container(self.target, cname, self._cancel_event)
            self._queue.put(("restart_done", ok, msg))

        threading.Thread(target=worker, daemon=True).start()

    def _on_copy_logs(self) -> None:
        content = self.log_text.get("1.0", tk.END).strip()
        if not content:
            return
        self.clipboard_clear()
        self.clipboard_append(content)
        self.var_status.set("Copied container logs to clipboard.")
        self.lbl_status.configure(fg=FG_SUCCESS)

    def _apply_snapshot(self, snap: DockerSnapshot) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        if not snap.success:
            self.var_status.set(snap.error_message or "Failed to inspect Docker.")
            self.lbl_status.configure(fg=FG_ERROR)
            return
        if not snap.docker_available:
            self.var_status.set("Docker CLI was not found on this server.")
            self.lbl_status.configure(fg=FG_WARNING)
            return

        for ctr in snap.containers:
            lowered_status = ctr.status.lower()
            if ctr.state == "running" and "unhealthy" not in lowered_status:
                tag = "uptodate"
            elif ctr.state in ("exited", "dead") or "unhealthy" in lowered_status:
                tag = "error"
            else:
                tag = "updates"
            self.tree.insert(
                "",
                tk.END,
                values=(ctr.name, ctr.image or "-", ctr.state or "-", ctr.status or "-"),
                tags=(tag,),
            )

        running_cnt = sum(1 for c in snap.containers if c.state == "running")
        self.var_status.set(f"Found {len(snap.containers)} container(s) ({running_cnt} running).")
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
                    cname, ok, output = item[1], item[2], item[3]
                    if ok:
                        self.var_status.set(f"Showing last 50 log lines for '{cname}'.")
                        self.lbl_status.configure(fg=FG_SUCCESS)
                        self._set_log_output(output)
                    else:
                        self.var_status.set(output)
                        self.lbl_status.configure(fg=FG_ERROR)
                elif kind == "restart_done":
                    self._set_busy(False)
                    ok, msg = item[1], item[2]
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
