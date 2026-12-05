"""Modal dialog for pushing or pulling files over OpenSSH SCP."""

from __future__ import annotations

from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from ssh_updater.domain.models import ServerTarget
from ssh_updater.infrastructure.scp_runner import (
    ScpTransferResult,
    ScpTransferRunner,
    validate_remote_path,
)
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
    FONT_SECTION,
    FONT_SMALL,
    apply_dark_titlebar,
    make_button,
    make_entry,
)
from ssh_updater.ui.views import configure_tree_tags


class FileTransferDialog(tk.Toplevel):
    """Push a local file to one or more servers, or pull a remote file to local disk via scp."""

    _MODE_PUSH = "Push (Local -> Server(s))"
    _MODE_PULL = "Pull (Server -> Local)"

    def __init__(
        self,
        parent: tk.Tk,
        targets: list[ServerTarget],
        connect_timeout: int = 15,
    ) -> None:
        super().__init__(parent)
        self.targets = targets
        self.runner = ScpTransferRunner(connect_timeout=connect_timeout)
        self._cancel_event = threading.Event()
        self._queue: queue.Queue = queue.Queue()
        self._after_id: str | None = None
        self._busy = False

        self.var_mode = tk.StringVar(value=self._MODE_PUSH)
        self.var_local_path = tk.StringVar(value="")
        self.var_remote_path = tk.StringVar(value="/tmp/")
        self.var_status = tk.StringVar(
            value=f"Target server(s): {', '.join(t.alias for t in targets)}"
        )

        self.title("File Transfer (SCP)")
        self.geometry("720x520")
        self.minsize(600, 440)
        self.configure(bg=BG_SURFACE)
        self.transient(parent)
        self.grab_set()

        self._build_dialog()
        apply_dark_titlebar(self)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Escape>", lambda _e: self._on_close())
        center_dialog(self, parent)
        self._poll_queue()

    def _build_dialog(self) -> None:
        body = tk.Frame(self, bg=BG_SURFACE, padx=18, pady=14)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(5, weight=1)

        tk.Label(
            body,
            text="Quick File Transfer via OpenSSH SCP",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 8))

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
        self.lbl_status.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(0, 10))

        tk.Label(body, text="Direction:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=2, column=0, sticky="w", padx=(0, 8), pady=(0, 8)
        )
        self.combo_mode = ttk.Combobox(
            body,
            textvariable=self.var_mode,
            values=(self._MODE_PUSH, self._MODE_PULL),
            state="readonly",
            style="Modern.TCombobox",
            width=28,
        )
        self.combo_mode.grid(row=2, column=1, columnspan=2, sticky="w", pady=(0, 8))

        tk.Label(body, text="Local File:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=3, column=0, sticky="w", padx=(0, 8), pady=(0, 8)
        )
        make_entry(body, self.var_local_path, width=40).grid(
            row=3, column=1, sticky="ew", ipady=4, padx=(0, 8), pady=(0, 8)
        )
        self.btn_browse = make_button(body, "Browse...", self._on_browse, variant="secondary", padx=10, pady=4)
        self.btn_browse.grid(row=3, column=2, pady=(0, 8))

        tk.Label(body, text="Remote Path:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=4, column=0, sticky="w", padx=(0, 8), pady=(0, 10)
        )
        make_entry(body, self.var_remote_path, width=40).grid(
            row=4, column=1, columnspan=2, sticky="ew", ipady=4, pady=(0, 10)
        )

        tree_wrap = tk.Frame(body, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        tree_wrap.grid(row=5, column=0, columnspan=3, sticky="nsew", pady=(0, 10))
        tree_wrap.grid_rowconfigure(0, weight=1)
        tree_wrap.grid_columnconfigure(0, weight=1)

        self.tree = ttk.Treeview(
            tree_wrap,
            columns=("alias", "status", "details"),
            show="headings",
            style="Modern.Treeview",
            selectmode="browse",
        )
        self.tree.heading("alias", text="Server", anchor="w")
        self.tree.heading("status", text="Status", anchor="center")
        self.tree.heading("details", text="Details", anchor="w")
        self.tree.column("alias", width=150, minwidth=100, anchor="w", stretch=False)
        self.tree.column("status", width=110, minwidth=85, anchor="center", stretch=False)
        self.tree.column("details", width=360, minwidth=180, anchor="w", stretch=True)
        configure_tree_tags(self.tree)
        self.tree.grid(row=0, column=0, sticky="nsew")

        scroll = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview, style="Vertical.TScrollbar")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)

        for t in self.targets:
            self.tree.insert("", tk.END, iid=t.alias, values=(t.alias, "Pending", "-"), tags=("pending",))

        footer = tk.Frame(body, bg=BG_SURFACE)
        footer.grid(row=6, column=0, columnspan=3, sticky="ew")
        self.btn_start = make_button(footer, "Start Transfer", self._on_start, variant="primary", padx=14, pady=5)
        self.btn_start.pack(side="right")
        self.btn_cancel = make_button(footer, "Cancel", self._on_cancel_or_close, variant="secondary", padx=12, pady=5)
        self.btn_cancel.pack(side="right", padx=(0, 8))

    def _on_browse(self) -> None:
        if self.var_mode.get() == self._MODE_PUSH:
            chosen = filedialog.askopenfilename(title="Select Local File to Push", parent=self)
        else:
            chosen = filedialog.asksaveasfilename(title="Save Pulled File As", parent=self)
        if chosen:
            self.var_local_path.set(chosen)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        self.btn_start.configure(state=state)
        self.btn_browse.configure(state=state)
        self.combo_mode.configure(state="disabled" if busy else "readonly")

    def _on_start(self) -> None:
        if self._busy:
            return
        local_raw = self.var_local_path.get().strip()
        remote_raw = self.var_remote_path.get().strip()
        if not local_raw:
            messagebox.showerror("Validation Error", "Local file path is required.", parent=self)
            return
        try:
            remote_clean = validate_remote_path(remote_raw)
        except ValueError as exc:
            messagebox.showerror("Validation Error", str(exc), parent=self)
            return

        is_push = self.var_mode.get() == self._MODE_PUSH
        local_path = Path(local_raw)
        if is_push and not local_path.is_file():
            messagebox.showerror("File Not Found", f"Local file not found:\n{local_path}", parent=self)
            return
        if not is_push and len(self.targets) > 1:
            messagebox.showinfo(
                "Pull Target",
                f"Pull downloads from a single server. Using '{self.targets[0].alias}'.",
                parent=self,
            )

        active_targets = self.targets if is_push else [self.targets[0]]
        for t in active_targets:
            if self.tree.exists(t.alias):
                self.tree.item(t.alias, values=(t.alias, "Running...", "-"), tags=("running",))

        self._cancel_event.clear()
        self._set_busy(True)
        self.var_status.set(f"Transferring via scp ({'push' if is_push else 'pull'})...")
        self.lbl_status.configure(fg=FG_INFO)

        def worker() -> None:
            if is_push:
                results = self.runner.push_file_batch(
                    targets=active_targets,
                    local_path=local_path,
                    remote_path=remote_clean,
                    workers=min(3, len(active_targets)),
                    cancel_event=self._cancel_event,
                    on_server_done=lambda r: self._queue.put(("item_done", r)),
                )
            else:
                res = self.runner.pull_file(active_targets[0], remote_clean, local_path, self._cancel_event)
                self._queue.put(("item_done", res))
                results = [res]
            self._queue.put(("all_done", results))

        threading.Thread(target=worker, daemon=True).start()

    def _poll_queue(self) -> None:
        try:
            while True:
                item = self._queue.get_nowait()
                kind = item[0]
                if kind == "item_done":
                    res: ScpTransferResult = item[1]
                    if self.tree.exists(res.alias):
                        if res.success:
                            self.tree.item(
                                res.alias,
                                values=(res.alias, "Success", f"Completed in {res.duration_sec:.2f}s"),
                                tags=("uptodate",),
                            )
                        elif res.cancelled:
                            self.tree.item(
                                res.alias,
                                values=(res.alias, "Cancelled", res.error_message),
                                tags=("cancelled",),
                            )
                        else:
                            self.tree.item(
                                res.alias,
                                values=(res.alias, "Failed", res.error_message),
                                tags=("error",),
                            )
                elif kind == "all_done":
                    results: list[ScpTransferResult] = item[1]
                    self._set_busy(False)
                    ok_cnt = sum(1 for r in results if r.success)
                    self.var_status.set(f"Transfer complete: {ok_cnt}/{len(results)} succeeded.")
                    self.lbl_status.configure(fg=FG_SUCCESS if ok_cnt == len(results) else FG_ERROR)
        except queue.Empty:
            pass
        self._after_id = self.after(50, self._poll_queue)

    def _on_cancel_or_close(self) -> None:
        if self._busy:
            self._cancel_event.set()
            self.var_status.set("Cancelling transfer...")
        else:
            self._on_close()

    def _on_close(self) -> None:
        self._cancel_event.set()
        if self._after_id is not None:
            try:
                self.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        self.destroy()
