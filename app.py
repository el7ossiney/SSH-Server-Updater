"""Desktop GUI application with SQLite server storage, auto-loop updates, and run logs."""

from concurrent.futures import ThreadPoolExecutor, as_completed
import ctypes
from datetime import datetime
from pathlib import Path
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from db_store import DatabaseStore
from distros import get_distro, get_distro_by_label, list_distro_labels
from models import RunLogEntry, ServerRunResult, ServerTarget
from ssh_config_parser import SshConfigHost, parse_ssh_config_hosts
from ssh_runner import SshAliasRunner


def _resolve_app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


APP_DIR = _resolve_app_dir()
ENV_PATH = APP_DIR / ".env"
DB_PATH = APP_DIR / "updater.db"

BG_ROOT = "#0f172a"
BG_PANEL = "#1e293b"
BG_TERMINAL = "#020617"
BG_BUTTON = "#334155"
BG_BUTTON_HOVER = "#475569"
BG_ACCENT = "#2563eb"
BG_ACCENT_HOVER = "#1d4ed8"
BG_DANGER = "#dc2626"
BG_DANGER_HOVER = "#b91c1c"
BG_SUCCESS = "#064e3b"
BG_WARNING = "#78350f"
BG_ERROR = "#7f1d1d"
BG_INFO_BANNER = "#1e3a8a"

BORDER_COLOR = "#334155"
FG_PRIMARY = "#f8fafc"
FG_MUTED = "#94a3b8"
FG_SUCCESS = "#6ee7b7"
FG_WARNING = "#fcd34d"
FG_ERROR = "#fca5a5"
FG_INFO = "#93c5fd"

FONT_UI = ("Segoe UI", 10)
FONT_UI_BOLD = ("Segoe UI", 10, "bold")
FONT_TITLE = ("Segoe UI", 13, "bold")
FONT_SECTION = ("Segoe UI", 11, "bold")
FONT_MONO = ("Consolas", 10)


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _scrub_secret(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


class ServerDialog(tk.Toplevel):
    """Modal dialog for adding or editing a server stored in SQLite."""

    def __init__(
        self,
        parent: tk.Tk,
        existing: ServerTarget | None = None,
    ) -> None:
        super().__init__(parent)
        self.existing = existing
        self.result: tuple[str, str | None, bool, str, str] | None = None

        self.title("Edit Server" if existing else "Add Server")
        self.configure(bg=BG_PANEL)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self.var_alias = tk.StringVar(value=existing.alias if existing else "")
        default_distro_label = get_distro(existing.distro if existing else "auto").label
        self.var_distro = tk.StringVar(value=default_distro_label)
        self.var_password = tk.StringVar(value="")
        self.var_show_pw = tk.BooleanVar(value=False)
        self.var_clear_pw = tk.BooleanVar(value=False)
        self.var_enabled = tk.BooleanVar(value=existing.enabled if existing else True)
        self.var_notes = tk.StringVar(value=existing.notes if existing else "")

        self._build_dialog()
        self.bind("<Escape>", lambda _e: self.destroy())
        self.bind("<Return>", lambda _e: self._on_submit())

        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(0, px)}+{max(0, py)}")
        self.entry_alias.focus_set()

    def _make_entry(
        self,
        parent: tk.Widget,
        var: tk.StringVar,
        show: str = "",
        width: int = 34,
    ) -> tk.Entry:
        return tk.Entry(
            parent,
            textvariable=var,
            show=show,
            width=width,
            bg=BG_ROOT,
            fg=FG_PRIMARY,
            insertbackground=FG_PRIMARY,
            disabledbackground="#172033",
            disabledforeground=FG_MUTED,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDER_COLOR,
            highlightcolor=BG_ACCENT,
            font=FONT_UI,
        )

    def _build_dialog(self) -> None:
        body = tk.Frame(self, bg=BG_PANEL, padx=18, pady=16)
        body.pack(fill="both", expand=True)

        tk.Label(
            body,
            text="SSH Alias (from ~/.ssh/config)",
            bg=BG_PANEL,
            fg=FG_MUTED,
            font=FONT_UI,
            anchor="w",
        ).grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))

        self.entry_alias = self._make_entry(body, self.var_alias)
        self.entry_alias.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 10))

        tk.Label(
            body,
            text="Linux Distribution",
            bg=BG_PANEL,
            fg=FG_MUTED,
            font=FONT_UI,
            anchor="w",
        ).grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 4))

        self.combo_distro = ttk.Combobox(
            body,
            textvariable=self.var_distro,
            values=list_distro_labels(),
            state="readonly",
            width=32,
            font=FONT_UI,
        )
        self.combo_distro.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(0, 10))

        pw_label = "Sudo Password"
        if self.existing is not None:
            pw_label = "Sudo Password (leave blank to keep existing)"
        tk.Label(
            body,
            text=pw_label,
            bg=BG_PANEL,
            fg=FG_MUTED,
            font=FONT_UI,
            anchor="w",
        ).grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 4))

        self.entry_pw = self._make_entry(body, self.var_password, show="•", width=28)
        self.entry_pw.grid(row=5, column=0, sticky="ew", padx=(0, 8), pady=(0, 6))

        tk.Checkbutton(
            body,
            text="Show",
            variable=self.var_show_pw,
            command=lambda: self.entry_pw.configure(show="" if self.var_show_pw.get() else "•"),
            bg=BG_PANEL,
            fg=FG_MUTED,
            selectcolor=BG_ROOT,
            activebackground=BG_PANEL,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=5, column=1, sticky="w", pady=(0, 6))

        next_row = 6
        if self.existing is not None:
            tk.Checkbutton(
                body,
                text="Clear stored sudo password (use empty / NOPASSWD)",
                variable=self.var_clear_pw,
                command=self._sync_clear_pw,
                bg=BG_PANEL,
                fg=FG_MUTED,
                selectcolor=BG_ROOT,
                activebackground=BG_PANEL,
                activeforeground=FG_PRIMARY,
                font=FONT_UI,
            ).grid(row=next_row, column=0, columnspan=2, sticky="w", pady=(0, 8))
            next_row += 1

        tk.Label(
            body,
            text="Notes (optional)",
            bg=BG_PANEL,
            fg=FG_MUTED,
            font=FONT_UI,
            anchor="w",
        ).grid(row=next_row, column=0, columnspan=2, sticky="ew", pady=(2, 4))
        next_row += 1

        self.entry_notes = self._make_entry(body, self.var_notes)
        self.entry_notes.grid(row=next_row, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        next_row += 1

        tk.Checkbutton(
            body,
            text="Enabled (include in auto-loop on startup)",
            variable=self.var_enabled,
            bg=BG_PANEL,
            fg=FG_PRIMARY,
            selectcolor=BG_ROOT,
            activebackground=BG_PANEL,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=next_row, column=0, columnspan=2, sticky="w", pady=(0, 14))
        next_row += 1

        btn_bar = tk.Frame(body, bg=BG_PANEL)
        btn_bar.grid(row=next_row, column=0, columnspan=2, sticky="e")

        tk.Button(
            btn_bar,
            text="Cancel",
            command=self.destroy,
            bg=BG_BUTTON,
            fg=FG_PRIMARY,
            activebackground=BG_BUTTON_HOVER,
            activeforeground=FG_PRIMARY,
            relief="flat",
            padx=14,
            pady=6,
            cursor="hand2",
            font=FONT_UI,
        ).pack(side="left", padx=(0, 8))

        tk.Button(
            btn_bar,
            text="Save Server",
            command=self._on_submit,
            bg=BG_ACCENT,
            fg=FG_PRIMARY,
            activebackground=BG_ACCENT_HOVER,
            activeforeground=FG_PRIMARY,
            relief="flat",
            padx=14,
            pady=6,
            cursor="hand2",
            font=FONT_UI_BOLD,
        ).pack(side="left")

    def _sync_clear_pw(self) -> None:
        if self.var_clear_pw.get():
            self.var_password.set("")
            self.entry_pw.configure(state="disabled")
        else:
            self.entry_pw.configure(state="normal")

    def _on_submit(self) -> None:
        alias = self.var_alias.get().strip()
        if not alias:
            messagebox.showerror("Validation Error", "SSH Alias is required.", parent=self)
            return

        if self.existing is None:
            pw_value: str | None = self.var_password.get()
        elif self.var_clear_pw.get():
            pw_value = ""
        elif self.var_password.get() == "":
            pw_value = None
        else:
            pw_value = self.var_password.get()

        distro_key = get_distro_by_label(self.var_distro.get()).key
        self.result = (
            alias,
            pw_value,
            bool(self.var_enabled.get()),
            self.var_notes.get().strip(),
            distro_key,
        )
        self.destroy()


class ImportSshConfigDialog(tk.Toplevel):
    """Modal dialog for importing SSH aliases discovered in ~/.ssh/config."""

    def __init__(
        self,
        parent: tk.Tk,
        discovered: list[SshConfigHost],
        existing_aliases: set[str],
    ) -> None:
        super().__init__(parent)
        self.discovered = discovered
        self.existing_aliases = existing_aliases
        self.result: list[tuple[str, str, str]] | None = None

        self.title("Import from ~/.ssh/config")
        self.configure(bg=BG_PANEL)
        self.resizable(True, True)
        self.minsize(480, 440)
        self.transient(parent)
        self.grab_set()

        self.check_vars: list[tuple[str, tk.BooleanVar, bool]] = []
        self.var_distro = tk.StringVar(value=get_distro("auto").label)
        self.var_sudo_pw = tk.StringVar(value="")
        self.var_show_pw = tk.BooleanVar(value=False)

        self._build_dialog()
        self.bind("<Escape>", lambda _e: self.destroy())

        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"520x500+{max(0, px)}+{max(0, py)}")

    def _build_dialog(self) -> None:
        body = tk.Frame(self, bg=BG_PANEL, padx=16, pady=14)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(2, weight=1)

        tk.Label(
            body,
            text="Select SSH aliases found in ~/.ssh/config:",
            bg=BG_PANEL,
            fg=FG_PRIMARY,
            font=FONT_UI_BOLD,
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", pady=(0, 8))

        sel_bar = tk.Frame(body, bg=BG_PANEL)
        sel_bar.grid(row=1, column=0, sticky="ew", pady=(0, 6))

        tk.Button(
            sel_bar,
            text="Select All",
            command=lambda: self._set_all(True),
            bg=BG_BUTTON,
            fg=FG_PRIMARY,
            activebackground=BG_BUTTON_HOVER,
            activeforeground=FG_PRIMARY,
            relief="flat",
            padx=10,
            pady=4,
            cursor="hand2",
            font=FONT_UI,
        ).pack(side="left", padx=(0, 6))

        tk.Button(
            sel_bar,
            text="Select None",
            command=lambda: self._set_all(False),
            bg=BG_BUTTON,
            fg=FG_PRIMARY,
            activebackground=BG_BUTTON_HOVER,
            activeforeground=FG_PRIMARY,
            relief="flat",
            padx=10,
            pady=4,
            cursor="hand2",
            font=FONT_UI,
        ).pack(side="left")

        list_wrap = tk.Frame(body, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER_COLOR)
        list_wrap.grid(row=2, column=0, sticky="nsew", pady=(0, 10))
        list_wrap.grid_rowconfigure(0, weight=1)
        list_wrap.grid_columnconfigure(0, weight=1)

        canvas = tk.Canvas(list_wrap, bg=BG_TERMINAL, highlightthickness=0, borderwidth=0)
        canvas.grid(row=0, column=0, sticky="nsew")
        scroll = tk.Scrollbar(list_wrap, orient="vertical", command=canvas.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        canvas.configure(yscrollcommand=scroll.set)

        inner = tk.Frame(canvas, bg=BG_TERMINAL, padx=8, pady=6)
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win_id, width=e.width))

        for host in self.discovered:
            already = host.alias in self.existing_aliases
            var = tk.BooleanVar(value=not already)
            detail = f"{host.user + '@' if host.user else ''}{host.hostname}" if host.hostname else ""
            label = f"{host.alias}  ({detail})" if detail else host.alias
            if already:
                label = f"{label}  [already saved]"
            chk = tk.Checkbutton(
                inner,
                text=label,
                variable=var,
                state="disabled" if already else "normal",
                bg=BG_TERMINAL,
                fg=FG_MUTED if already else FG_PRIMARY,
                disabledforeground="#64748b",
                selectcolor=BG_ROOT,
                activebackground=BG_TERMINAL,
                activeforeground=FG_PRIMARY,
                anchor="w",
                font=FONT_UI,
            )
            chk.pack(fill="x", anchor="w", pady=2)
            self.check_vars.append((host.alias, var, already))

        opts = tk.Frame(body, bg=BG_PANEL)
        opts.grid(row=3, column=0, sticky="ew", pady=(0, 12))
        opts.grid_columnconfigure(1, weight=1)

        tk.Label(opts, text="Distribution:", bg=BG_PANEL, fg=FG_MUTED, font=FONT_UI).grid(
            row=0, column=0, sticky="w", padx=(0, 8), pady=4
        )
        ttk.Combobox(
            opts,
            textvariable=self.var_distro,
            values=list_distro_labels(),
            state="readonly",
            font=FONT_UI,
        ).grid(row=0, column=1, columnspan=2, sticky="ew", pady=4)

        tk.Label(opts, text="Shared Sudo Password:", bg=BG_PANEL, fg=FG_MUTED, font=FONT_UI).grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=4
        )
        self.entry_pw = tk.Entry(
            opts,
            textvariable=self.var_sudo_pw,
            show="•",
            bg=BG_ROOT,
            fg=FG_PRIMARY,
            insertbackground=FG_PRIMARY,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDER_COLOR,
            highlightcolor=BG_ACCENT,
            font=FONT_UI,
        )
        self.entry_pw.grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=4)

        tk.Checkbutton(
            opts,
            text="Show",
            variable=self.var_show_pw,
            command=lambda: self.entry_pw.configure(show="" if self.var_show_pw.get() else "•"),
            bg=BG_PANEL,
            fg=FG_MUTED,
            selectcolor=BG_ROOT,
            activebackground=BG_PANEL,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=1, column=2, sticky="w", pady=4)

        btn_bar = tk.Frame(body, bg=BG_PANEL)
        btn_bar.grid(row=4, column=0, sticky="e")

        tk.Button(
            btn_bar,
            text="Cancel",
            command=self.destroy,
            bg=BG_BUTTON,
            fg=FG_PRIMARY,
            activebackground=BG_BUTTON_HOVER,
            activeforeground=FG_PRIMARY,
            relief="flat",
            padx=14,
            pady=6,
            cursor="hand2",
            font=FONT_UI,
        ).pack(side="left", padx=(0, 8))

        tk.Button(
            btn_bar,
            text="Import Selected",
            command=self._on_import,
            bg=BG_ACCENT,
            fg=FG_PRIMARY,
            activebackground=BG_ACCENT_HOVER,
            activeforeground=FG_PRIMARY,
            relief="flat",
            padx=14,
            pady=6,
            cursor="hand2",
            font=FONT_UI_BOLD,
        ).pack(side="left")

    def _set_all(self, value: bool) -> None:
        for _alias, var, already in self.check_vars:
            if not already:
                var.set(value)

    def _on_import(self) -> None:
        distro_key = get_distro_by_label(self.var_distro.get()).key
        sudo_pw = self.var_sudo_pw.get()
        selected = [
            (alias, sudo_pw, distro_key)
            for alias, var, already in self.check_vars
            if not already and var.get()
        ]
        if not selected:
            messagebox.showinfo("No Servers Selected", "Select at least one new alias to import.", parent=self)
            return
        self.result = selected
        self.destroy()


class SshUpdaterApp:
    """Main Tkinter controller for SQLite-backed multi-server SSH updates and logs."""

    def __init__(
        self,
        root: tk.Tk,
        auto_start: bool = True,
        env_path: Path = ENV_PATH,
        db_path: Path = DB_PATH,
    ) -> None:
        self.root = root
        self.env_path = Path(env_path)
        self.db_path = Path(db_path)
        self.db = DatabaseStore(self.db_path)
        self.runner = SshAliasRunner()

        self.servers: list[ServerTarget] = []
        self.row_by_alias: dict[str, str] = {}
        self.run_results: dict[str, ServerRunResult] = {}

        self.ui_queue: queue.Queue[tuple] = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self.is_running = False
        self._after_id: str | None = None

        self.var_history_filter = tk.StringVar(value="All")
        self.var_parallel = tk.StringVar(value="3")
        self.active_workers = 1

        self._configure_window()
        self._build_ui()

        imported = self.db.import_from_env_if_empty(self.env_path)
        self._reload_servers_table()
        self._refresh_history_tab()

        if imported > 0:
            self._append_log(
                f"[INIT] Imported {imported} server(s) from .env into SQLite ({self.db_path.name}).\n",
                "info",
            )

        self._poll_queue()

        if auto_start and any(s.enabled for s in self.servers):
            self.root.after(250, self._on_run_all)

    def _configure_window(self) -> None:
        self.root.title("SSH Server Updater")
        self.root.geometry("1080x740")
        self.root.minsize(900, 600)
        self.root.configure(bg=BG_ROOT)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure("Dark.TNotebook", background=BG_ROOT, borderwidth=0)
        style.configure(
            "Dark.TNotebook.Tab",
            background=BG_BUTTON,
            foreground=FG_MUTED,
            padding=(14, 6),
            font=FONT_UI_BOLD,
        )
        style.map(
            "Dark.TNotebook.Tab",
            background=[("selected", BG_PANEL)],
            foreground=[("selected", FG_PRIMARY)],
        )

        style.configure(
            "Dark.Treeview",
            background=BG_TERMINAL,
            fieldbackground=BG_TERMINAL,
            foreground="#e2e8f0",
            bordercolor=BORDER_COLOR,
            rowheight=28,
            font=FONT_UI,
        )
        style.configure(
            "Dark.Treeview.Heading",
            background="#334155",
            foreground=FG_PRIMARY,
            relief="flat",
            font=FONT_UI_BOLD,
        )
        style.map(
            "Dark.Treeview",
            background=[("selected", "#1d4ed8")],
            foreground=[("selected", FG_PRIMARY)],
        )

    def _make_button(
        self,
        parent: tk.Widget,
        text: str,
        command,
        bg: str = BG_BUTTON,
        hover_bg: str = BG_BUTTON_HOVER,
        padx: int = 12,
        pady: int = 6,
    ) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=FG_PRIMARY,
            activebackground=hover_bg,
            activeforeground=FG_PRIMARY,
            disabledforeground="#64748b",
            relief="flat",
            bd=0,
            padx=padx,
            pady=pady,
            cursor="hand2",
            font=FONT_UI_BOLD if bg in (BG_ACCENT, BG_DANGER) else FONT_UI,
        )

    def _build_ui(self) -> None:
        container = tk.Frame(self.root, bg=BG_ROOT, padx=14, pady=14)
        container.pack(fill="both", expand=True)
        container.grid_columnconfigure(0, weight=1)
        container.grid_rowconfigure(1, weight=1)

        # Top Header & Action Bar
        top_card = tk.Frame(
            container,
            bg=BG_PANEL,
            padx=14,
            pady=12,
            highlightthickness=1,
            highlightbackground=BORDER_COLOR,
        )
        top_card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        top_card.grid_columnconfigure(0, weight=1)

        header_row = tk.Frame(top_card, bg=BG_PANEL)
        header_row.grid(row=0, column=0, sticky="ew")

        tk.Label(
            header_row,
            text="SSH Server Updater",
            bg=BG_PANEL,
            fg=FG_PRIMARY,
            font=FONT_TITLE,
            anchor="w",
        ).pack(side="left")

        tk.Label(
            header_row,
            text=f"SQLite DB: {self.db_path}",
            bg=BG_PANEL,
            fg=FG_MUTED,
            font=FONT_MONO,
            anchor="e",
        ).pack(side="right")

        btn_row1 = tk.Frame(top_card, bg=BG_PANEL)
        btn_row1.grid(row=1, column=0, sticky="ew", pady=(10, 0))

        self.btn_run = self._make_button(
            btn_row1,
            "Run All",
            self._on_run_all,
            bg=BG_ACCENT,
            hover_bg=BG_ACCENT_HOVER,
            padx=14,
            pady=6,
        )
        self.btn_run.pack(side="left", padx=(0, 6))

        self.btn_check_only = self._make_button(
            btn_row1,
            "Check Only",
            self._on_check_only,
            padx=12,
            pady=6,
        )
        self.btn_check_only.pack(side="left", padx=(0, 6))

        self.btn_run_selected = self._make_button(
            btn_row1,
            "Run Selected",
            self._on_run_selected,
            padx=12,
            pady=6,
        )
        self.btn_run_selected.configure(state="disabled")
        self.btn_run_selected.pack(side="left", padx=(0, 6))

        self.btn_stop = self._make_button(btn_row1, "Stop", self._on_stop, padx=12, pady=6)
        self.btn_stop.configure(state="disabled")
        self.btn_stop.pack(side="left", padx=(0, 14))

        tk.Label(btn_row1, text="Parallel:", bg=BG_PANEL, fg=FG_MUTED, font=FONT_UI).pack(
            side="left", padx=(0, 6)
        )
        self.combo_parallel = ttk.Combobox(
            btn_row1,
            textvariable=self.var_parallel,
            values=("1", "2", "3", "5"),
            state="readonly",
            width=4,
            font=FONT_UI,
        )
        self.combo_parallel.pack(side="left")

        self.btn_clear = self._make_button(btn_row1, "Clear Log", self._on_clear_log, padx=12, pady=6)
        self.btn_clear.pack(side="right")

        btn_row2 = tk.Frame(top_card, bg=BG_PANEL)
        btn_row2.grid(row=2, column=0, sticky="ew", pady=(8, 0))

        self.btn_import_ssh = self._make_button(
            btn_row2, "Import SSH Config", self._on_import_ssh_config, padx=12, pady=6
        )
        self.btn_import_ssh.pack(side="left", padx=(0, 6))

        self.btn_add = self._make_button(btn_row2, "Add Server", self._on_add_server, padx=12, pady=6)
        self.btn_add.pack(side="left", padx=(0, 6))

        self.btn_edit = self._make_button(btn_row2, "Edit Server", self._on_edit_server, padx=12, pady=6)
        self.btn_edit.pack(side="left", padx=(0, 6))

        self.btn_delete = self._make_button(btn_row2, "Delete Server", self._on_delete_server, padx=12, pady=6)
        self.btn_delete.pack(side="left")

        self.btn_reboot = self._make_button(
            btn_row2,
            "Reboot Selected",
            self._on_reboot_selected,
            bg=BG_DANGER,
            hover_bg=BG_DANGER_HOVER,
            padx=12,
            pady=6,
        )
        self.btn_reboot.configure(state="disabled")
        self.btn_reboot.pack(side="right")

        self.status_banner = tk.Label(
            top_card,
            text="Ready",
            bg=BG_ROOT,
            fg=FG_MUTED,
            font=FONT_UI_BOLD,
            anchor="w",
            padx=12,
            pady=8,
            justify="left",
            wraplength=980,
        )
        self.status_banner.grid(row=3, column=0, sticky="ew", pady=(10, 0))

        # Tabbed Workspace
        self.notebook = ttk.Notebook(container, style="Dark.TNotebook")
        self.notebook.grid(row=1, column=0, sticky="nsew")

        self._build_live_tab()
        self._build_history_tab()

    def _build_live_tab(self) -> None:
        tab = tk.Frame(self.notebook, bg=BG_ROOT, pady=8)
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=2)
        tab.grid_rowconfigure(1, weight=3)
        self.notebook.add(tab, text="Servers & Live Run")

        # Servers Table
        table_card = tk.Frame(
            tab,
            bg=BG_PANEL,
            padx=12,
            pady=10,
            highlightthickness=1,
            highlightbackground=BORDER_COLOR,
        )
        table_card.grid(row=0, column=0, sticky="nsew", pady=(0, 10))
        table_card.grid_rowconfigure(1, weight=1)
        table_card.grid_columnconfigure(0, weight=1)

        tk.Label(
            table_card,
            text="Configured Servers (SQLite)",
            bg=BG_PANEL,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", pady=(0, 6))

        tree_wrap = tk.Frame(table_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER_COLOR)
        tree_wrap.grid(row=1, column=0, sticky="nsew")
        tree_wrap.grid_rowconfigure(0, weight=1)
        tree_wrap.grid_columnconfigure(0, weight=1)

        cols = ("alias", "distro", "enabled", "status", "updates", "reboot", "last_run")
        self.tree = ttk.Treeview(
            tree_wrap,
            columns=cols,
            show="headings",
            style="Dark.Treeview",
            selectmode="browse",
        )
        self.tree.heading("alias", text="Alias", anchor="w")
        self.tree.heading("distro", text="Distro", anchor="w")
        self.tree.heading("enabled", text="Enabled", anchor="center")
        self.tree.heading("status", text="Status", anchor="w")
        self.tree.heading("updates", text="Updates", anchor="w")
        self.tree.heading("reboot", text="Reboot Required", anchor="w")
        self.tree.heading("last_run", text="Last Run", anchor="w")

        self.tree.column("alias", width=140, minwidth=100, stretch=False)
        self.tree.column("distro", width=115, minwidth=90, stretch=False)
        self.tree.column("enabled", width=70, minwidth=60, anchor="center", stretch=False)
        self.tree.column("status", width=215, minwidth=150, stretch=True)
        self.tree.column("updates", width=120, minwidth=95, stretch=False)
        self.tree.column("reboot", width=215, minwidth=150, stretch=True)
        self.tree.column("last_run", width=150, minwidth=125, stretch=False)

        self._configure_tree_tags(self.tree)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._refresh_buttons())
        self.tree.bind("<Double-1>", lambda _e: self._on_edit_server())

        tree_scroll = tk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview)
        tree_scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=tree_scroll.set)

        # Live Output Terminal
        term_card = tk.Frame(
            tab,
            bg=BG_PANEL,
            padx=12,
            pady=10,
            highlightthickness=1,
            highlightbackground=BORDER_COLOR,
        )
        term_card.grid(row=1, column=0, sticky="nsew")
        term_card.grid_rowconfigure(1, weight=1)
        term_card.grid_columnconfigure(0, weight=1)

        tk.Label(
            term_card,
            text="Live Output",
            bg=BG_PANEL,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", pady=(0, 6))

        term_wrap = tk.Frame(term_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER_COLOR)
        term_wrap.grid(row=1, column=0, sticky="nsew")
        term_wrap.grid_rowconfigure(0, weight=1)
        term_wrap.grid_columnconfigure(0, weight=1)

        self.log_text = tk.Text(
            term_wrap,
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
        self.log_text.grid(row=0, column=0, sticky="nsew")

        term_scroll = tk.Scrollbar(term_wrap, orient="vertical", command=self.log_text.yview)
        term_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=term_scroll.set)

        self.log_text.tag_configure("info", foreground=FG_INFO)
        self.log_text.tag_configure("success", foreground=FG_SUCCESS)
        self.log_text.tag_configure("warning", foreground=FG_WARNING)
        self.log_text.tag_configure("error", foreground=FG_ERROR)
        self.log_text.tag_configure("normal", foreground="#e2e8f0")

    def _build_history_tab(self) -> None:
        tab = tk.Frame(self.notebook, bg=BG_ROOT, pady=8)
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=2)
        tab.grid_rowconfigure(2, weight=3)
        self.notebook.add(tab, text="Logs History")

        # Filter Bar
        filter_bar = tk.Frame(
            tab,
            bg=BG_PANEL,
            padx=12,
            pady=8,
            highlightthickness=1,
            highlightbackground=BORDER_COLOR,
        )
        filter_bar.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        tk.Label(filter_bar, text="Server:", bg=BG_PANEL, fg=FG_MUTED, font=FONT_UI).pack(
            side="left", padx=(0, 8)
        )
        self.combo_history_filter = ttk.Combobox(
            filter_bar,
            textvariable=self.var_history_filter,
            state="readonly",
            width=26,
            values=["All"],
        )
        self.combo_history_filter.pack(side="left", padx=(0, 10))
        self.combo_history_filter.bind("<<ComboboxSelected>>", lambda _e: self._refresh_history_tab())

        self._make_button(filter_bar, "Refresh", self._refresh_history_tab, padx=12, pady=4).pack(
            side="left"
        )

        # History Treeview
        hist_card = tk.Frame(
            tab,
            bg=BG_PANEL,
            padx=12,
            pady=10,
            highlightthickness=1,
            highlightbackground=BORDER_COLOR,
        )
        hist_card.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
        hist_card.grid_rowconfigure(0, weight=1)
        hist_card.grid_columnconfigure(0, weight=1)

        hist_wrap = tk.Frame(hist_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER_COLOR)
        hist_wrap.grid(row=0, column=0, sticky="nsew")
        hist_wrap.grid_rowconfigure(0, weight=1)
        hist_wrap.grid_columnconfigure(0, weight=1)

        hcols = ("time", "alias", "action", "status", "updates", "reboot", "duration")
        self.history_tree = ttk.Treeview(
            hist_wrap,
            columns=hcols,
            show="headings",
            style="Dark.Treeview",
            selectmode="browse",
        )
        self.history_tree.heading("time", text="Time", anchor="w")
        self.history_tree.heading("alias", text="Alias", anchor="w")
        self.history_tree.heading("action", text="Action", anchor="center")
        self.history_tree.heading("status", text="Status", anchor="w")
        self.history_tree.heading("updates", text="Updates", anchor="w")
        self.history_tree.heading("reboot", text="Reboot", anchor="w")
        self.history_tree.heading("duration", text="Duration", anchor="e")

        self.history_tree.column("time", width=155, minwidth=130, stretch=False)
        self.history_tree.column("alias", width=150, minwidth=100, stretch=False)
        self.history_tree.column("action", width=85, minwidth=70, anchor="center", stretch=False)
        self.history_tree.column("status", width=190, minwidth=130, stretch=True)
        self.history_tree.column("updates", width=105, minwidth=80, stretch=False)
        self.history_tree.column("reboot", width=210, minwidth=120, stretch=True)
        self.history_tree.column("duration", width=85, minwidth=70, anchor="e", stretch=False)

        self._configure_tree_tags(self.history_tree)
        self.history_tree.grid(row=0, column=0, sticky="nsew")
        self.history_tree.bind("<<TreeviewSelect>>", self._on_select_history_row)

        hscroll = tk.Scrollbar(hist_wrap, orient="vertical", command=self.history_tree.yview)
        hscroll.grid(row=0, column=1, sticky="ns")
        self.history_tree.configure(yscrollcommand=hscroll.set)

        # Saved Log Detail Viewer
        detail_card = tk.Frame(
            tab,
            bg=BG_PANEL,
            padx=12,
            pady=10,
            highlightthickness=1,
            highlightbackground=BORDER_COLOR,
        )
        detail_card.grid(row=2, column=0, sticky="nsew")
        detail_card.grid_rowconfigure(1, weight=1)
        detail_card.grid_columnconfigure(0, weight=1)

        tk.Label(
            detail_card,
            text="Saved Run Log Detail",
            bg=BG_PANEL,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", pady=(0, 6))

        detail_wrap = tk.Frame(detail_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER_COLOR)
        detail_wrap.grid(row=1, column=0, sticky="nsew")
        detail_wrap.grid_rowconfigure(0, weight=1)
        detail_wrap.grid_columnconfigure(0, weight=1)

        self.history_detail_text = tk.Text(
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
        self.history_detail_text.grid(row=0, column=0, sticky="nsew")

        dscroll = tk.Scrollbar(detail_wrap, orient="vertical", command=self.history_detail_text.yview)
        dscroll.grid(row=0, column=1, sticky="ns")
        self.history_detail_text.configure(yscrollcommand=dscroll.set)

    @staticmethod
    def _configure_tree_tags(tree: ttk.Treeview) -> None:
        tree.tag_configure("pending", foreground=FG_MUTED)
        tree.tag_configure("running", foreground=FG_INFO)
        tree.tag_configure("uptodate", foreground=FG_SUCCESS)
        tree.tag_configure("upgraded", foreground="#34d399")
        tree.tag_configure("updates", foreground=FG_WARNING)
        tree.tag_configure("reboot", foreground=FG_WARNING, background="#451a03")
        tree.tag_configure("error", foreground=FG_ERROR, background="#450a0a")
        tree.tag_configure("cancelled", foreground="#fdba74")

    def _reload_servers_table(self) -> None:
        self.servers = self.db.list_servers(only_enabled=False)
        for item_id in self.tree.get_children():
            self.tree.delete(item_id)
        self.row_by_alias.clear()

        for srv in self.servers:
            distro_label = get_distro(srv.distro).short_label
            enabled_label = "Yes" if srv.enabled else "No"
            if srv.last_status:
                status_text = (
                    "Updates available (check only)"
                    if srv.last_status == "updates_available"
                    else srv.last_status
                )
                updates_text = str(srv.last_updates)
                if srv.last_reboot_required:
                    pkgs = ", ".join(srv.last_reboot_packages)
                    reboot_text = f"YES ({pkgs})" if pkgs else "YES"
                    tag = "reboot"
                elif "error" in srv.last_status or "failed" in srv.last_status:
                    reboot_text = "-"
                    tag = "error"
                elif srv.last_status == "cancelled":
                    reboot_text = "-"
                    tag = "cancelled"
                elif srv.last_status == "updates_available":
                    reboot_text = "No"
                    tag = "updates"
                elif srv.last_status == "upgraded":
                    reboot_text = "No"
                    tag = "upgraded"
                else:
                    reboot_text = "No"
                    tag = "uptodate"
            else:
                status_text = "Pending" if srv.enabled else "Disabled"
                updates_text = "-"
                reboot_text = "-"
                tag = "pending"

            item_id = self.tree.insert(
                "",
                tk.END,
                values=(
                    srv.alias,
                    distro_label,
                    enabled_label,
                    status_text,
                    updates_text,
                    reboot_text,
                    srv.last_run_at or "-",
                ),
                tags=(tag,),
            )
            self.row_by_alias[srv.alias] = item_id

        if not self.servers:
            self._set_banner(
                "No servers saved in SQLite yet. Click 'Add Server' to add your SSH aliases and sudo passwords.",
                BG_WARNING,
                FG_WARNING,
            )
        elif not self.is_running:
            enabled_count = sum(1 for s in self.servers if s.enabled)
            self._set_banner(
                f"Loaded {len(self.servers)} server(s) ({enabled_count} enabled) from SQLite — ready.",
                BG_ROOT,
                FG_MUTED,
            )

        self._refresh_buttons()

    def _refresh_history_tab(self) -> None:
        aliases = ["All", *self.db.list_logged_aliases()]
        self.combo_history_filter.configure(values=aliases)
        selected_filter = self.var_history_filter.get()
        if selected_filter not in aliases:
            selected_filter = "All"
            self.var_history_filter.set("All")

        alias_arg = None if selected_filter == "All" else selected_filter
        entries = self.db.list_recent_logs(alias=alias_arg, limit=200)

        for item_id in self.history_tree.get_children():
            self.history_tree.delete(item_id)

        for entry in entries:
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
            self.history_tree.insert(
                "",
                tk.END,
                iid=str(entry.id),
                values=(
                    entry.started_at,
                    entry.alias,
                    entry.action,
                    entry.status,
                    updates_text,
                    reboot_text,
                    f"{entry.duration_sec:.1f}s",
                ),
                tags=(tag,),
            )

    def _on_select_history_row(self, _event=None) -> None:
        sel = self.history_tree.selection()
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
        header_lines.append("-" * 72)
        full_text = "\n".join(header_lines) + "\n" + (entry.output_log or "(no output captured)")

        self.history_detail_text.configure(state="normal")
        self.history_detail_text.delete("1.0", tk.END)
        self.history_detail_text.insert("1.0", full_text)
        self.history_detail_text.configure(state="disabled")

    def _set_banner(self, text: str, bg: str, fg: str) -> None:
        self.status_banner.configure(text=text, bg=bg, fg=fg)

    def _append_log(self, text: str, tag: str = "normal") -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert(tk.END, text, tag)
        self.log_text.see(tk.END)
        self.log_text.configure(state="disabled")

    def _on_clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state="disabled")

    def _selected_server(self) -> ServerTarget | None:
        sel = self.tree.selection()
        if not sel:
            return None
        values = self.tree.item(sel[0], "values")
        if not values:
            return None
        alias = str(values[0])
        return next((s for s in self.servers if s.alias == alias), None)

    def _refresh_buttons(self) -> None:
        if self.is_running:
            self.btn_run.configure(state="disabled")
            self.btn_check_only.configure(state="disabled")
            self.btn_run_selected.configure(state="disabled")
            self.btn_stop.configure(state="normal")
            self.combo_parallel.configure(state="disabled")
            self.btn_import_ssh.configure(state="disabled")
            self.btn_add.configure(state="disabled")
            self.btn_edit.configure(state="disabled")
            self.btn_delete.configure(state="disabled")
            self.btn_reboot.configure(state="disabled")
        else:
            self.btn_run.configure(state="normal")
            self.btn_check_only.configure(state="normal")
            self.btn_stop.configure(state="disabled")
            self.combo_parallel.configure(state="readonly")
            self.btn_import_ssh.configure(state="normal")
            self.btn_add.configure(state="normal")
            selected = self._selected_server()
            self.btn_run_selected.configure(state="normal" if selected else "disabled")
            self.btn_edit.configure(state="normal" if selected else "disabled")
            self.btn_delete.configure(state="normal" if selected else "disabled")
            can_reboot = bool(
                selected
                and (
                    (selected.alias in self.run_results and self.run_results[selected.alias].reboot_required)
                    or selected.last_reboot_required
                )
            )
            self.btn_reboot.configure(state="normal" if can_reboot else "disabled")

    def _on_import_ssh_config(self) -> None:
        if self.is_running:
            return
        discovered = parse_ssh_config_hosts()
        if not discovered:
            messagebox.showinfo(
                "No Hosts Found",
                "No concrete Host aliases were found in ~/.ssh/config.",
            )
            return

        existing_aliases = {s.alias for s in self.servers}
        dlg = ImportSshConfigDialog(self.root, discovered=discovered, existing_aliases=existing_aliases)
        self.root.wait_window(dlg)
        if not dlg.result:
            return

        added = 0
        for alias, sudo_pw, distro_key in dlg.result:
            try:
                self.db.add_server(alias=alias, sudo_password=sudo_pw, enabled=True, distro=distro_key)
                added += 1
            except ValueError:
                continue
        self._reload_servers_table()
        if added > 0:
            self._append_log(f"[IMPORT] Added {added} server(s) from ~/.ssh/config.\n", "info")

    def _on_add_server(self) -> None:
        if self.is_running:
            return
        dlg = ServerDialog(self.root, existing=None)
        self.root.wait_window(dlg)
        if dlg.result is None:
            return
        alias, pw, enabled, notes, distro_key = dlg.result
        try:
            self.db.add_server(
                alias=alias,
                sudo_password=pw or "",
                enabled=enabled,
                notes=notes,
                distro=distro_key,
            )
            self._reload_servers_table()
        except Exception as exc:
            messagebox.showerror("Cannot Add Server", str(exc))

    def _on_edit_server(self) -> None:
        if self.is_running:
            return
        selected = self._selected_server()
        if selected is None or selected.id is None:
            return
        dlg = ServerDialog(self.root, existing=selected)
        self.root.wait_window(dlg)
        if dlg.result is None:
            return
        alias, pw, enabled, notes, distro_key = dlg.result
        try:
            self.db.update_server(
                server_id=selected.id,
                alias=alias,
                sudo_password=pw,
                enabled=enabled,
                notes=notes,
                distro=distro_key,
            )
            self._reload_servers_table()
        except Exception as exc:
            messagebox.showerror("Cannot Update Server", str(exc))

    def _on_delete_server(self) -> None:
        if self.is_running:
            return
        selected = self._selected_server()
        if selected is None or selected.id is None:
            return
        if not messagebox.askyesno("Delete Server", f"Delete server '{selected.alias}' from SQLite?"):
            return
        self.db.delete_server(selected.id)
        self._reload_servers_table()

    def _on_run_all(self) -> None:
        if self.is_running:
            return
        enabled_targets = self.db.list_servers(only_enabled=True)
        if not enabled_targets:
            self._set_banner(
                "No enabled servers found in SQLite. Click 'Add Server' or 'Import SSH Config'.",
                BG_WARNING,
                FG_WARNING,
            )
            self._append_log("\n[INFO] No enabled servers to run.\n", "warning")
            return
        self._start_batch(enabled_targets, check_only=False)

    def _on_check_only(self) -> None:
        if self.is_running:
            return
        enabled_targets = self.db.list_servers(only_enabled=True)
        if not enabled_targets:
            self._set_banner(
                "No enabled servers found in SQLite. Click 'Add Server' or 'Import SSH Config'.",
                BG_WARNING,
                FG_WARNING,
            )
            self._append_log("\n[INFO] No enabled servers to check.\n", "warning")
            return
        self._start_batch(enabled_targets, check_only=True)

    def _on_run_selected(self) -> None:
        if self.is_running:
            return
        selected = self._selected_server()
        if selected is None:
            return
        self._start_batch([selected], check_only=False)

    def _start_batch(self, targets: list[ServerTarget], check_only: bool = False) -> None:
        self.run_results.clear()
        self._reload_servers_table()
        self.cancel_event.clear()
        self.is_running = True

        total = len(targets)
        try:
            requested_workers = int(self.var_parallel.get() or "3")
        except ValueError:
            requested_workers = 3
        workers = 1 if total <= 1 else max(1, min(requested_workers, total))
        self.active_workers = workers
        self._refresh_buttons()

        batch_id = datetime.now().strftime("%Y%m%d-%H%M%S")
        mode_label = "check-only" if check_only else "update"
        self._set_banner(
            f"Starting {mode_label} for {total} server(s) (parallel={workers})...",
            BG_INFO_BANNER,
            FG_INFO,
        )
        self._append_log(
            f"\n=== Starting {mode_label} batch {batch_id} for {total} server(s) (workers={workers}) ===\n",
            "info",
        )

        def run_one(idx: int, target: ServerTarget) -> None:
            if self.cancel_event.is_set():
                return

            started_at = _now_str()
            t0 = time.monotonic()
            server_lines: list[str] = []

            self.ui_queue.put(("log", f"\n--- [{idx + 1}/{total}] {target.alias} ---\n", "info"))

            def on_output(line: str, buf=server_lines, secret=target.sudo_password, alias=target.alias) -> None:
                clean_line = _scrub_secret(line, secret)
                buf.append(clean_line)
                if workers > 1 and clean_line.strip():
                    ui_line = f"[{alias}] {clean_line}"
                else:
                    ui_line = clean_line
                self.ui_queue.put(("log", ui_line, "normal"))

            result = self.runner.run_server(
                target=target,
                on_output=on_output,
                on_stage=lambda stage, i=idx, a=target.alias: self.ui_queue.put(
                    ("server_stage", i, a, total, stage)
                ),
                cancel_event=self.cancel_event,
                check_only=check_only,
            )

            finished_at = _now_str()
            duration_sec = round(time.monotonic() - t0, 2)

            if result.cancelled:
                db_status = "cancelled"
            elif not result.success:
                db_status = "error"
            elif check_only:
                db_status = "updates_available" if result.updates_found > 0 else "up_to_date"
            elif result.upgraded:
                db_status = "upgraded"
            else:
                db_status = "up_to_date"

            output_log = _scrub_secret("".join(server_lines), target.sudo_password)
            self.db.record_run(
                RunLogEntry(
                    alias=target.alias,
                    action="check" if check_only else "update",
                    batch_id=batch_id,
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_sec=duration_sec,
                    status=db_status,
                    success=result.success,
                    updates_found=result.updates_found,
                    upgraded=result.upgraded,
                    reboot_required=result.reboot_required,
                    reboot_packages=list(result.reboot_packages),
                    error_message=_scrub_secret(result.error_message, target.sudo_password),
                    output_log=output_log,
                )
            )
            self.db.update_server_last_run(
                alias=target.alias,
                status=db_status,
                updates_found=result.updates_found,
                reboot_required=result.reboot_required,
                reboot_packages=list(result.reboot_packages),
                finished_at=finished_at,
            )

            self.ui_queue.put(("server_done", result, finished_at))

        def coordinator() -> None:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(run_one, idx, target) for idx, target in enumerate(targets)]
                for fut in as_completed(futures):
                    try:
                        fut.result()
                    except Exception as exc:
                        self.ui_queue.put(("log", f"\n[INTERNAL ERROR] {exc}\n", "error"))

            self.ui_queue.put(("all_done", self.cancel_event.is_set(), check_only, total))

        self.worker_thread = threading.Thread(target=coordinator, daemon=True)
        self.worker_thread.start()

    def _on_stop(self) -> None:
        if self.is_running:
            self.cancel_event.set()
            self.runner.terminate_active()
            self._set_banner("Stopping batch run...", BG_WARNING, FG_WARNING)
            self._append_log("\n[STOPPING...]\n", "warning")

    def _on_reboot_selected(self) -> None:
        if self.is_running:
            return
        selected = self._selected_server()
        if selected is None:
            return

        if not messagebox.askyesno(
            "Confirm Reboot",
            f"Reboot server '{selected.alias}' now?\n\nActive services and SSH sessions on '{selected.alias}' will restart.",
        ):
            return

        self.cancel_event.clear()
        self.is_running = True
        self._refresh_buttons()
        self._set_banner(f"Rebooting {selected.alias}...", BG_WARNING, FG_WARNING)
        self._append_log(f"\n=== Rebooting {selected.alias} ===\n", "warning")

        def worker() -> None:
            started_at = _now_str()
            t0 = time.monotonic()
            lines: list[str] = []

            def on_output(line: str) -> None:
                clean_line = _scrub_secret(line, selected.sudo_password)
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
                    error_message="" if ok else _scrub_secret(msg, selected.sudo_password),
                    output_log=_scrub_secret("".join(lines), selected.sudo_password),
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

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()

    def _handle_server_stage(self, idx: int, alias: str, total: int, stage: str) -> None:
        stage_labels = {
            "connecting": "Connecting...",
            "updating": "Checking for updates...",
            "upgrading": "Installing updates...",
            "checking_reboot": "Checking reboot status...",
        }
        label = stage_labels.get(stage, stage)
        if self.active_workers > 1:
            self._set_banner(
                f"Running {total} server(s) (parallel={self.active_workers}) — {alias}: {label}",
                BG_INFO_BANNER,
                FG_INFO,
            )
        else:
            self._set_banner(f"Running {idx + 1}/{total}: {alias} — {label}", BG_INFO_BANNER, FG_INFO)
        row_id = self.row_by_alias.get(alias)
        if row_id:
            current = self.tree.item(row_id, "values")
            self.tree.item(
                row_id,
                values=(current[0], current[1], current[2], label, current[4], current[5], current[6]),
                tags=("running",),
            )

    def _handle_server_done(self, result: ServerRunResult, finished_at: str) -> None:
        self.run_results[result.alias] = result
        row_id = self.row_by_alias.get(result.alias)
        current_vals = self.tree.item(row_id, "values") if row_id else None
        distro_label = str(current_vals[1]) if current_vals else "Auto"
        enabled_label = str(current_vals[2]) if current_vals else "Yes"

        if result.cancelled:
            if row_id:
                self.tree.item(
                    row_id,
                    values=(result.alias, distro_label, enabled_label, "Cancelled", "-", "-", finished_at),
                    tags=("cancelled",),
                )
            self._append_log(f"[{result.alias}] Cancelled.\n", "warning")
            self._refresh_history_tab()
            return

        if not result.success:
            if row_id:
                self.tree.item(
                    row_id,
                    values=(
                        result.alias,
                        distro_label,
                        enabled_label,
                        f"Failed: {result.error_message}",
                        "-",
                        "-",
                        finished_at,
                    ),
                    tags=("error",),
                )
            self._append_log(f"[{result.alias}] ERROR: {result.error_message}\n", "error")
            self._refresh_history_tab()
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
            self._append_log(
                f"[{result.alias}] {status_text} — *** REBOOT REQUIRED *** {f'({pkgs})' if pkgs else ''}\n",
                "warning",
            )
        else:
            reboot_text = "No"
            tag = base_tag
            log_tag = "warning" if base_tag == "updates" else "success"
            self._append_log(f"[{result.alias}] {status_text} — No reboot required.\n", log_tag)

        if row_id:
            self.tree.item(
                row_id,
                values=(
                    result.alias,
                    distro_label,
                    enabled_label,
                    status_text,
                    updates_text,
                    reboot_text,
                    finished_at,
                ),
                tags=(tag,),
            )
        self._refresh_history_tab()

    def _handle_all_done(self, cancelled: bool, check_only: bool, total: int) -> None:
        self.is_running = False
        upgraded = sum(1 for r in self.run_results.values() if r.success and r.upgraded)
        with_updates = sum(1 for r in self.run_results.values() if r.success and r.updates_found > 0)
        reboots = sum(1 for r in self.run_results.values() if r.success and r.reboot_required)
        failed = sum(1 for r in self.run_results.values() if not r.success and not r.cancelled)

        if cancelled:
            self._set_banner(
                f"Cancelled: {len(self.run_results)}/{total} processed | {upgraded} upgraded | {reboots} needs reboot | {failed} failed",
                BG_WARNING,
                FG_WARNING,
            )
        else:
            if check_only:
                summary = f"Check complete: {total} checked | {with_updates} with updates | {reboots} needs reboot | {failed} failed"
            else:
                summary = f"All done: {total} checked | {upgraded} upgraded | {reboots} needs reboot | {failed} failed"

            if failed > 0:
                self._set_banner(summary, BG_ERROR, FG_ERROR)
            elif reboots > 0 or (check_only and with_updates > 0):
                self._set_banner(summary, BG_WARNING, FG_WARNING)
            else:
                self._set_banner(summary, BG_SUCCESS, FG_SUCCESS)
            self._append_log(f"\n=== {summary} ===\n", "info")

        self.servers = self.db.list_servers(only_enabled=False)
        self._refresh_history_tab()
        self._refresh_buttons()

    def _handle_reboot_done(self, alias: str, ok: bool, msg: str, finished_at: str) -> None:
        self.is_running = False
        row_id = self.row_by_alias.get(alias)
        if row_id:
            vals = list(self.tree.item(row_id, "values"))
            if ok:
                vals[3] = "Reboot initiated"
                vals[5] = "No"
                vals[6] = finished_at
                self.tree.item(row_id, values=tuple(vals), tags=("uptodate",))
                if alias in self.run_results:
                    self.run_results[alias].reboot_required = False
            else:
                vals[3] = f"Reboot failed: {msg}"
                vals[6] = finished_at
                self.tree.item(row_id, values=tuple(vals), tags=("error",))

        if ok:
            self._set_banner(msg, BG_SUCCESS, FG_SUCCESS)
            self._append_log(f"\n[REBOOT] {msg}\n", "success")
        else:
            self._set_banner(f"Reboot failed: {msg}", BG_ERROR, FG_ERROR)
            self._append_log(f"\n[ERROR] {msg}\n", "error")

        self.servers = self.db.list_servers(only_enabled=False)
        self._refresh_history_tab()
        self._refresh_buttons()

    def _poll_queue(self) -> None:
        try:
            while True:
                item = self.ui_queue.get_nowait()
                kind = item[0]
                if kind == "log":
                    self._append_log(item[1], item[2])
                elif kind == "server_stage":
                    self._handle_server_stage(item[1], item[2], item[3], item[4])
                elif kind == "server_done":
                    self._handle_server_done(item[1], item[2])
                elif kind == "all_done":
                    self._handle_all_done(item[1], item[2], item[3])
                elif kind == "reboot_done":
                    self._handle_reboot_done(item[1], item[2], item[3], item[4])
        except queue.Empty:
            pass
        self._after_id = self.root.after(50, self._poll_queue)

    def _on_close(self) -> None:
        self.cancel_event.set()
        self.runner.terminate_active()
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except Exception:
                pass
        self.root.destroy()


def create_app(
    auto_start: bool = True,
    env_path: Path = ENV_PATH,
    db_path: Path = DB_PATH,
) -> tk.Tk:
    """Create and configure the Tkinter root window."""
    _enable_dpi_awareness()
    root = tk.Tk()
    root._app = SshUpdaterApp(root, auto_start=auto_start, env_path=env_path, db_path=db_path)
    return root


if __name__ == "__main__":
    app_root = create_app(auto_start=True)
    app_root.mainloop()
