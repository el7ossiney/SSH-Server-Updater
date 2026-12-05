"""Fleet Console view for ad-hoc commands and reusable snippets."""

from datetime import datetime
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Callable

from ssh_updater.application.batch_runner import run_fleet_command
from ssh_updater.domain.models import CommandSnippet, FleetCommandResult, ServerTarget
from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner
from ssh_updater.ui.theme import (
    ACCENT_INFO,
    ACCENT_SUCCESS,
    ACCENT_WARNING,
    BG_CANVAS,
    BG_INFO,
    BG_SUCCESS,
    BG_SURFACE,
    BG_TERMINAL,
    BG_WARNING,
    BORDER,
    FG_INFO,
    FG_MUTED,
    FG_PRIMARY,
    FG_SUCCESS,
    FG_WARNING,
    FONT_MONO,
    FONT_SECTION,
    FONT_SMALL,
    FONT_UI,
    make_button,
    make_card,
    make_entry,
)
from ssh_updater.ui.views import attach_tree_context_menu, configure_tree_tags, copy_text_widget

_FLEET_HEADER_PREFIXES = (
    "filesystem",
    "total ",
    "unit ",
    "container id",
    "pid ",
    "user ",
    "name ",
    "proto ",
    "repo id",
    "active internet",
)


def _format_fleet_preview(output: str, error_message: str = "") -> str:
    """Return a concise single-line preview, skipping tabular header lines when data follows."""
    lines = [ln.strip() for ln in (output or "").splitlines() if ln.strip()]
    if not lines:
        text = (error_message or "").strip()
    else:
        first_norm = " ".join(lines[0].lower().split())
        if len(lines) >= 2 and first_norm.startswith(_FLEET_HEADER_PREFIXES):
            text = lines[1]
            if len(lines) > 2:
                text = f"{text} (+{len(lines) - 2} more)"
        else:
            text = lines[0]
    if len(text) > 120:
        return text[:117] + "..."
    return text


class FleetView:
    """Manages Fleet Console widgets, saved command snippets, and ad-hoc output."""

    def __init__(
        self,
        parent: tk.Frame,
        root: tk.Tk,
        db: DatabaseStore,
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

        self.var_snippet = tk.StringVar(value="")
        self.var_cmd = tk.StringVar(value="uptime")
        self.var_sudo = tk.BooleanVar(value=False)
        self.var_scope = tk.StringVar(value="Current Group (Enabled)")
        self.snippets: list[CommandSnippet] = []
        self.results: dict[str, FleetCommandResult] = {}

        self._build(parent)

    def _build(self, parent: tk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        bar = make_card(parent, padx=14, pady=10, bg=BG_SURFACE)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        bar.grid_columnconfigure(0, weight=1)

        r1 = tk.Frame(bar, bg=BG_SURFACE)
        r1.grid(row=0, column=0, sticky="ew")
        tk.Label(r1, text="Snippet:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.combo_snippet = ttk.Combobox(
            r1,
            textvariable=self.var_snippet,
            state="readonly",
            style="Modern.TCombobox",
            width=24,
        )
        self.combo_snippet.pack(side="left", padx=(0, 6))
        self.combo_snippet.bind("<<ComboboxSelected>>", lambda _e: self._on_snippet_selected())

        make_button(r1, "Save Snippet", self._on_save_snippet, padx=10, pady=4).pack(
            side="left", padx=(0, 6)
        )
        make_button(r1, "Delete Snippet", self._on_delete_snippet, padx=10, pady=4).pack(
            side="left", padx=(0, 14)
        )

        tk.Label(r1, text="Scope:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.combo_scope = ttk.Combobox(
            r1,
            textvariable=self.var_scope,
            values=("Current Group (Enabled)", "Selected on Dashboard"),
            state="readonly",
            style="Modern.TCombobox",
            width=22,
        )
        self.combo_scope.pack(side="left")

        r2 = tk.Frame(bar, bg=BG_SURFACE)
        r2.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        r2.grid_columnconfigure(1, weight=1)

        tk.Label(r2, text="Command:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=0, column=0, padx=(0, 8)
        )
        self.entry_cmd = make_entry(r2, self.var_cmd, width=24)
        self.entry_cmd.grid(row=0, column=1, sticky="ew", ipady=4, padx=(0, 10))
        self.entry_cmd.bind("<Return>", lambda _e: self._on_run_command())

        tk.Checkbutton(
            r2,
            text="Use sudo",
            variable=self.var_sudo,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=0, column=2, padx=(0, 10))

        self.btn_run = make_button(
            r2, "Run Command", self._on_run_command, variant="primary", padx=14, pady=5
        )
        self.btn_run.grid(row=0, column=3, padx=(0, 6))

        make_button(r2, "Export Output", self._on_export_output, padx=12, pady=5).grid(row=0, column=4)

        paned = tk.PanedWindow(
            parent,
            orient="vertical",
            bg=BG_CANVAS,
            sashwidth=7,
            sashrelief="flat",
            bd=0,
        )
        paned.grid(row=1, column=0, sticky="nsew")

        res_card = make_card(paned, padx=12, pady=10, bg=BG_SURFACE)
        res_card.grid_rowconfigure(0, weight=1)
        res_card.grid_columnconfigure(0, weight=1)

        res_wrap = tk.Frame(res_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        res_wrap.grid(row=0, column=0, sticky="nsew")
        res_wrap.grid_rowconfigure(0, weight=1)
        res_wrap.grid_columnconfigure(0, weight=1)

        fcols = ("alias", "status", "exit_code", "duration", "preview")
        self.tree = ttk.Treeview(
            res_wrap,
            columns=fcols,
            show="headings",
            style="Modern.Treeview",
            selectmode="browse",
        )
        fheadings = [
            ("alias", "Alias", 150, 100, "w", False),
            ("status", "Status", 120, 90, "w", False),
            ("exit_code", "Exit", 70, 55, "center", False),
            ("duration", "Duration", 90, 70, "e", False),
            ("preview", "Output Preview", 420, 200, "w", True),
        ]
        for col_id, text, width, minw, anchor, stretch in fheadings:
            self.tree.heading(col_id, text=text, anchor=anchor)
            self.tree.column(col_id, width=width, minwidth=minw, anchor=anchor, stretch=stretch)

        configure_tree_tags(self.tree)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", self.on_select_row)
        attach_tree_context_menu(self.tree, self._build_context_menu_items)

        fscroll = ttk.Scrollbar(res_wrap, orient="vertical", command=self.tree.yview, style="Vertical.TScrollbar")
        fscroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=fscroll.set)

        out_card = make_card(paned, padx=12, pady=10, bg=BG_SURFACE)
        out_card.grid_rowconfigure(1, weight=1)
        out_card.grid_columnconfigure(0, weight=1)

        ohdr = tk.Frame(out_card, bg=BG_SURFACE)
        ohdr.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        tk.Label(ohdr, text="Selected Server Command Output", bg=BG_SURFACE, fg=FG_PRIMARY, font=FONT_SECTION).pack(
            side="left"
        )
        make_button(
            ohdr,
            "Copy",
            lambda: copy_text_widget(self.root, self.output_text, self._set_banner),
            variant="ghost",
            padx=10,
            pady=3,
        ).pack(side="right")
        make_button(
            ohdr,
            "Show All",
            self.show_all_outputs,
            variant="ghost",
            padx=10,
            pady=3,
        ).pack(side="right", padx=(0, 6))

        out_wrap = tk.Frame(out_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        out_wrap.grid(row=1, column=0, sticky="nsew")
        out_wrap.grid_rowconfigure(0, weight=1)
        out_wrap.grid_columnconfigure(0, weight=1)

        self.output_text = tk.Text(
            out_wrap,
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
        self.output_text.grid(row=0, column=0, sticky="nsew")

        oscroll = ttk.Scrollbar(out_wrap, orient="vertical", command=self.output_text.yview, style="Vertical.TScrollbar")
        oscroll.grid(row=0, column=1, sticky="ns")
        self.output_text.configure(yscrollcommand=oscroll.set)

        paned.add(res_card, minsize=170, stretch="always")
        paned.add(out_card, minsize=170, stretch="always")
        self.reload_snippets()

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
        self.btn_run.configure(state="disabled" if running else "normal")

    def reload_snippets(self) -> None:
        self.snippets = self.db.list_snippets()
        names = [s.name for s in self.snippets]
        self.combo_snippet.configure(values=names)
        if names and self.var_snippet.get() not in names:
            self.var_snippet.set(names[0])
            self._on_snippet_selected()

    def _on_snippet_selected(self) -> None:
        name = self.var_snippet.get().strip()
        for snip in self.snippets:
            if snip.name == name:
                self.var_cmd.set(snip.command)
                self.var_sudo.set(snip.use_sudo)
                return

    def _on_save_snippet(self) -> None:
        cmd_text = self.var_cmd.get().strip()
        if not cmd_text:
            messagebox.showerror("Validation Error", "Enter a command before saving a snippet.", parent=self.root)
            return
        name = simpledialog.askstring(
            "Save Command Snippet",
            "Snippet name:",
            initialvalue=self.var_snippet.get() or "",
            parent=self.root,
        )
        if name is None or not name.strip():
            return
        try:
            self.db.save_snippet(name.strip(), cmd_text, use_sudo=bool(self.var_sudo.get()))
            self.var_snippet.set(name.strip())
            self.reload_snippets()
            self._set_banner(f"Saved Fleet Console snippet '{name.strip()}'.", BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
        except Exception as exc:
            messagebox.showerror("Cannot Save Snippet", str(exc), parent=self.root)

    def _on_delete_snippet(self) -> None:
        name = self.var_snippet.get().strip()
        if not name:
            return
        if not messagebox.askyesno("Delete Snippet", f"Delete saved snippet '{name}'?", parent=self.root):
            return
        self.db.delete_snippet(name)
        self.var_snippet.set("")
        self.reload_snippets()

    def _resolve_targets(self) -> list[ServerTarget]:
        if self.var_scope.get() == "Selected on Dashboard":
            return self._get_selected_servers()
        return self._get_enabled_targets()

    def _on_run_command(self) -> None:
        if self._is_running():
            return
        cmd_text = self.var_cmd.get().strip()
        if not cmd_text:
            messagebox.showerror("Command Required", "Enter a command to execute.", parent=self.root)
            return
        targets = self._resolve_targets()
        if not targets:
            messagebox.showinfo(
                "No Targets",
                "No matching enabled or selected servers found for this scope.",
                parent=self.root,
            )
            return

        use_sudo = bool(self.var_sudo.get())
        try:
            workers = max(1, min(int(self.var_parallel.get() or "3"), len(targets)))
        except ValueError:
            workers = 1

        self.results.clear()
        for item_id in self.tree.get_children():
            self.tree.delete(item_id)
        for srv in targets:
            self.tree.insert("", tk.END, iid=srv.alias, values=(srv.alias, "Running...", "-", "-", ""), tags=("running",))

        self.cancel_event.clear()
        self._set_running(True)
        self._set_banner(f"Running fleet command across {len(targets)} server(s)...", BG_INFO, FG_INFO, ACCENT_INFO)

        def on_done(res: FleetCommandResult) -> None:
            self.ui_queue.put(("fleet_item_done", res))

        def worker() -> None:
            results = run_fleet_command(
                targets=targets,
                runner=self.runner,
                command=cmd_text,
                workers=workers,
                use_sudo=use_sudo,
                cancel_event=self.cancel_event,
                on_server_done=on_done,
            )
            self.ui_queue.put(("fleet_all_done", results, len(targets)))

        threading.Thread(target=worker, daemon=True).start()

    def handle_item_done(self, res: FleetCommandResult) -> None:
        self.results[res.alias] = res
        preview = _format_fleet_preview(res.output, res.error_message)
        status = "OK" if res.success else ("Cancelled" if res.cancelled else "Failed")
        tag = "uptodate" if res.success else ("cancelled" if res.cancelled else "error")
        if self.tree.exists(res.alias):
            self.tree.item(
                res.alias,
                values=(res.alias, status, str(res.exit_code), f"{res.duration_sec:.1f}s", preview or "-"),
                tags=(tag,),
            )

    def show_all_outputs(self) -> None:
        if not self.results:
            return
        ordered_aliases = [iid for iid in self.tree.get_children() if iid in self.results]
        for alias in self.results:
            if alias not in ordered_aliases:
                ordered_aliases.append(alias)
        sections: list[str] = []
        for alias in ordered_aliases:
            res = self.results[alias]
            hdr = f"=== {alias} (exit={res.exit_code}, {res.duration_sec:.2f}s) ==="
            body = (res.output or "").strip()
            if res.error_message:
                body = f"Error: {res.error_message}\n{body}".strip()
            sections.append(f"{hdr}\n{body or '(no output)'}")
        self.output_text.configure(state="normal")
        self.output_text.delete("1.0", tk.END)
        self.output_text.insert("1.0", "\n\n".join(sections))
        self.output_text.configure(state="disabled")

    def handle_all_done(self, results: list[FleetCommandResult], total: int) -> None:
        ok_cnt = sum(1 for r in results if r.success)
        fail_cnt = sum(1 for r in results if not r.success and not r.cancelled)
        summary = f"Fleet command finished: {ok_cnt}/{total} succeeded | {fail_cnt} failed"
        if fail_cnt > 0:
            self._set_banner(summary, BG_WARNING, FG_WARNING, ACCENT_WARNING)
        else:
            self._set_banner(summary, BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
        self.show_all_outputs()
        self._set_running(False)

    def on_select_row(self, _event=None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        res = self.results.get(sel[0])
        if res is None:
            return
        header = f"Alias: {res.alias} | Exit Code: {res.exit_code} | Duration: {res.duration_sec:.2f}s"
        if res.error_message:
            header += f"\nError: {res.error_message}"
        body = res.output or "(no output)"
        self.output_text.configure(state="normal")
        self.output_text.delete("1.0", tk.END)
        self.output_text.insert("1.0", f"{header}\n{'-' * 72}\n{body}")
        self.output_text.configure(state="disabled")

    def _on_export_output(self) -> None:
        if not self.results:
            messagebox.showinfo("No Output", "Run a Fleet Console command first.", parent=self.root)
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = filedialog.asksaveasfilename(
            title="Export Fleet Command Output",
            initialfile=f"fleet-output-{stamp}.txt",
            defaultextension=".txt",
            filetypes=[("Text files", "*.txt")],
            parent=self.root,
        )
        if not dest:
            return
        blocks = [
            f"=== {alias} (exit={res.exit_code}, {res.duration_sec:.2f}s) ===\n{res.output or res.error_message or '(no output)'}"
            for alias, res in self.results.items()
        ]
        Path(dest).write_text("\n\n".join(blocks) + "\n", encoding="utf-8")
        self._set_banner(f"Exported fleet output to {Path(dest).name}.", BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
