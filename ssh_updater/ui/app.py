"""Modern desktop GUI application for multi-distro SSH server updates and SQLite logs."""

import csv
from datetime import datetime
from pathlib import Path
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
import webbrowser

from ssh_updater import APP_VERSION, resolve_app_dir, resolve_data_dir, resource_path
from ssh_updater.application.batch_runner import (
    run_batch,
    run_fleet_command,
    run_health_sweep,
    run_rolling_reboot,
)
from ssh_updater.application.cli import run_cli
from ssh_updater.domain.distros import get_distro
from ssh_updater.domain.maintenance import is_within_window, load_maintenance_window
from ssh_updater.domain.models import (
    CommandSnippet,
    FleetCommandResult,
    RunLogEntry,
    ServerHealthSnapshot,
    ServerRunResult,
    ServerTarget,
)
from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.infrastructure.notifier import load_notification_config, notify_batch_summary
from ssh_updater.infrastructure.ssh_config_parser import parse_ssh_config_hosts
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner, scrub_secret
from ssh_updater.infrastructure.update_checker import (
    ReleaseInfo,
    check_latest_release_info,
    download_and_verify_release,
    launch_windows_installer,
)
from ssh_updater.ui.dialogs import (
    ImportSshConfigDialog,
    ManageGroupsDialog,
    ScheduleDialog,
    ServerDialog,
    SettingsDialog,
)
from ssh_updater.ui.theme import (
    ACCENT,
    ACCENT_ERROR,
    ACCENT_INFO,
    ACCENT_SUCCESS,
    ACCENT_WARNING,
    BG_CANVAS,
    BG_ERROR,
    BG_INFO,
    BG_RAIL,
    BG_SUCCESS,
    BG_SURFACE,
    BG_SURFACE_ALT,
    BG_TERMINAL,
    BG_WARNING,
    BORDER,
    FG_ERROR,
    FG_INFO,
    FG_MUTED,
    FG_PRIMARY,
    FG_SECONDARY,
    FG_SUCCESS,
    FG_WARNING,
    FONT_KPI,
    FONT_MONO,
    FONT_SECTION,
    FONT_SMALL,
    FONT_SMALL_BOLD,
    FONT_TITLE,
    FONT_UI,
    FONT_UI_BOLD,
    NAV_ACTIVE,
    apply_dark_titlebar,
    configure_ttk_styles,
    enable_dpi_awareness,
    make_button,
    make_card,
    make_entry,
)


APP_DIR = resolve_app_dir()
DATA_DIR = resolve_data_dir()
ENV_PATH = DATA_DIR / ".env"
DB_PATH = DATA_DIR / "updater.db"


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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


class SshUpdaterApp:
    """Main Tkinter controller for v2.0.0 cross-platform SSH Server Updater."""

    def __init__(
        self,
        root: tk.Tk,
        auto_start: bool = False,
        env_path: Path = ENV_PATH,
        db_path: Path = DB_PATH,
        check_updates: bool = False,
    ) -> None:
        self.root = root
        self.env_path = Path(env_path)
        self.db_path = Path(db_path)
        self.db = DatabaseStore(self.db_path)
        self.runner = SshAliasRunner()

        self.servers: list[ServerTarget] = []
        self.row_by_alias: dict[str, str] = {}
        self.run_results: dict[str, ServerRunResult] = {}
        self.fleet_results: dict[str, FleetCommandResult] = {}
        self.fleet_snippets: list[CommandSnippet] = []
        self.health_snapshots: list[ServerHealthSnapshot] = []

        self.ui_queue: queue.Queue[tuple] = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self.is_running = False
        self.active_workers = 1
        self.active_view = "dashboard"
        self._after_id: str | None = None

        self.var_group_filter = tk.StringVar(value="All Groups")
        self.var_server_search = tk.StringVar(value="")
        self.var_status_filter = tk.StringVar(value="All")
        self.var_history_filter = tk.StringVar(value="All")
        self.var_history_search = tk.StringVar(value="")
        self.var_parallel = tk.StringVar(value="3")
        self.var_canary = tk.BooleanVar(value=False)
        self.var_stop_on_error = tk.BooleanVar(value=False)
        self.var_fleet_snippet = tk.StringVar(value="")
        self.var_fleet_cmd = tk.StringVar(value="uptime")
        self.var_fleet_sudo = tk.BooleanVar(value=False)
        self.var_fleet_scope = tk.StringVar(value="Current Group (Enabled)")
        self.available_release: ReleaseInfo | None = None
        self.is_downloading_update = False

        self.kpi_vars = {
            "total": tk.StringVar(value="0"),
            "uptodate": tk.StringVar(value="0"),
            "reboot": tk.StringVar(value="0"),
            "failed": tk.StringVar(value="0"),
        }

        self._configure_window()
        self._build_layout()

        imported = self.db.import_from_env_if_empty(self.env_path)
        self._reload_servers_table()
        self._refresh_history_tab()

        if imported > 0:
            self._append_log(
                f"[INIT] Imported {imported} server(s) from .env into SQLite ({self.db_path.name}).\n",
                "info",
            )

        self._switch_view("dashboard")
        self._poll_queue()

        if check_updates:
            self._start_update_check()
        if auto_start and any(s.enabled for s in self.servers):
            self.root.after(250, self._on_run_all)

    def _configure_window(self) -> None:
        self.root.title(f"SSH Server Updater  v{APP_VERSION}")
        self.root.geometry("1180x760")
        self.root.minsize(960, 640)
        self.root.configure(bg=BG_CANVAS)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        icon_file = resource_path("assets/app.ico")
        if icon_file.exists():
            try:
                self.root.iconbitmap(str(icon_file))
            except Exception:
                pass

        configure_ttk_styles(self.root)
        apply_dark_titlebar(self.root)

    def _build_layout(self) -> None:
        shell = tk.Frame(self.root, bg=BG_CANVAS)
        shell.pack(fill="both", expand=True)
        shell.grid_columnconfigure(0, weight=0, minsize=196)
        shell.grid_columnconfigure(1, weight=1)
        shell.grid_rowconfigure(0, weight=1)

        self._build_sidebar(shell)
        self._build_main_area(shell)

    def _build_sidebar(self, parent: tk.Widget) -> None:
        rail = tk.Frame(
            parent,
            bg=BG_RAIL,
            padx=14,
            pady=18,
            highlightthickness=1,
            highlightbackground=BORDER,
        )
        rail.grid(row=0, column=0, sticky="nsew")
        rail.grid_rowconfigure(8, weight=1)
        rail.grid_columnconfigure(0, weight=1)

        # Brand Header
        brand = tk.Frame(rail, bg=BG_RAIL)
        brand.grid(row=0, column=0, sticky="ew", pady=(0, 20))

        tk.Label(
            brand,
            text="SSH Updater",
            bg=BG_RAIL,
            fg=FG_PRIMARY,
            font=FONT_TITLE,
            anchor="w",
        ).pack(anchor="w")

        badge_row = tk.Frame(brand, bg=BG_RAIL)
        badge_row.pack(anchor="w", pady=(4, 0))
        tk.Label(
            badge_row,
            text=f"v{APP_VERSION}",
            bg=BG_INFO,
            fg=FG_INFO,
            font=FONT_SMALL_BOLD,
            padx=7,
            pady=1,
        ).pack(side="left")

        self.lbl_update_badge = tk.Label(
            badge_row,
            text="",
            bg=BG_SUCCESS,
            fg=FG_SUCCESS,
            font=FONT_SMALL_BOLD,
            padx=6,
            pady=1,
            cursor="hand2",
        )

        # Navigation Buttons
        tk.Label(
            rail,
            text="WORKSPACE",
            bg=BG_RAIL,
            fg=FG_MUTED,
            font=FONT_SMALL_BOLD,
            anchor="w",
        ).grid(row=1, column=0, sticky="ew", pady=(0, 6))

        self.btn_nav_dash = make_button(
            rail,
            "  Dashboard",
            lambda: self._switch_view("dashboard"),
            variant="nav",
            padx=10,
            pady=9,
            anchor="w",
        )
        self.btn_nav_dash.grid(row=2, column=0, sticky="ew", pady=(0, 6))

        self.btn_nav_fleet = make_button(
            rail,
            "  Fleet Console",
            lambda: self._switch_view("fleet"),
            variant="nav",
            padx=10,
            pady=9,
            anchor="w",
        )
        self.btn_nav_fleet.grid(row=3, column=0, sticky="ew", pady=(0, 6))

        self.btn_nav_health = make_button(
            rail,
            "  Health & Inventory",
            lambda: self._switch_view("health"),
            variant="nav",
            padx=10,
            pady=9,
            anchor="w",
        )
        self.btn_nav_health.grid(row=4, column=0, sticky="ew", pady=(0, 6))

        self.btn_nav_hist = make_button(
            rail,
            "  Logs History",
            lambda: self._switch_view("history"),
            variant="nav",
            padx=10,
            pady=9,
            anchor="w",
        )
        self.btn_nav_hist.grid(row=5, column=0, sticky="ew", pady=(0, 6))

        self.btn_nav_schedule = make_button(
            rail,
            "  Schedule",
            self._on_open_schedule,
            variant="nav",
            padx=10,
            pady=9,
            anchor="w",
        )
        self.btn_nav_schedule.grid(row=6, column=0, sticky="ew", pady=(0, 6))

        self.btn_nav_settings = make_button(
            rail,
            "  Settings",
            self._on_open_settings,
            variant="nav",
            padx=10,
            pady=9,
            anchor="w",
        )
        self.btn_nav_settings.grid(row=7, column=0, sticky="ew")

        # Bottom Settings Card
        footer = tk.Frame(
            rail,
            bg=BG_SURFACE,
            padx=12,
            pady=12,
            highlightthickness=1,
            highlightbackground=BORDER,
        )
        footer.grid(row=9, column=0, sticky="ew")
        footer.grid_columnconfigure(0, weight=1)

        tk.Label(
            footer,
            text="Parallel Workers",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL_BOLD,
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", pady=(0, 6))

        self.combo_parallel = ttk.Combobox(
            footer,
            textvariable=self.var_parallel,
            values=("1", "2", "3", "5"),
            state="readonly",
            style="Modern.TCombobox",
        )
        self.combo_parallel.grid(row=1, column=0, sticky="ew", pady=(0, 8))

        tk.Checkbutton(
            footer,
            text="Canary first server",
            variable=self.var_canary,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_SMALL,
            anchor="w",
        ).grid(row=2, column=0, sticky="ew", pady=(0, 2))

        tk.Checkbutton(
            footer,
            text="Stop on first error",
            variable=self.var_stop_on_error,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_SMALL,
            anchor="w",
        ).grid(row=3, column=0, sticky="ew", pady=(0, 8))

        tk.Label(
            footer,
            text=f"DB: {self.db_path.name}",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_MONO,
            anchor="w",
        ).grid(row=4, column=0, sticky="ew")

    def _build_main_area(self, parent: tk.Widget) -> None:
        main = tk.Frame(parent, bg=BG_CANVAS, padx=16, pady=16)
        main.grid(row=0, column=1, sticky="nsew")
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(2, weight=1)

        # KPI Cards Row
        kpi_row = tk.Frame(main, bg=BG_CANVAS)
        kpi_row.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        kpi_row.grid_columnconfigure((0, 1, 2, 3), weight=1)

        kpi_specs = [
            ("total", "Total Servers", FG_PRIMARY),
            ("uptodate", "Up to Date", FG_SUCCESS),
            ("reboot", "Needs Reboot", FG_WARNING),
            ("failed", "Failed", FG_ERROR),
        ]
        for idx, (key, title, color) in enumerate(kpi_specs):
            pad_right = 0 if idx == 3 else 10
            card = make_card(kpi_row, padx=14, pady=10, bg=BG_SURFACE)
            card.grid(row=0, column=idx, sticky="ew", padx=(0, pad_right))
            tk.Label(card, text=title, bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL, anchor="w").pack(
                anchor="w"
            )
            tk.Label(
                card,
                textvariable=self.kpi_vars[key],
                bg=BG_SURFACE,
                fg=color,
                font=FONT_KPI,
                anchor="w",
            ).pack(anchor="w", pady=(2, 0))

        # Status Banner with 4px Left Accent Bar
        self.banner_card = tk.Frame(
            main,
            bg=BG_SURFACE,
            highlightthickness=1,
            highlightbackground=BORDER,
        )
        self.banner_card.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        self.banner_card.grid_columnconfigure(1, weight=1)

        self.banner_strip = tk.Frame(self.banner_card, bg=ACCENT_INFO, width=4)
        self.banner_strip.grid(row=0, column=0, sticky="ns")

        self.status_banner = tk.Label(
            self.banner_card,
            text="Ready",
            bg=BG_SURFACE,
            fg=FG_SECONDARY,
            font=FONT_UI_BOLD,
            anchor="w",
            padx=14,
            pady=9,
            justify="left",
            wraplength=880,
        )
        self.status_banner.grid(row=0, column=1, sticky="ew")

        # View Host
        self.view_host = tk.Frame(main, bg=BG_CANVAS)
        self.view_host.grid(row=2, column=0, sticky="nsew")
        self.view_host.grid_rowconfigure(0, weight=1)
        self.view_host.grid_columnconfigure(0, weight=1)

        self.view_dashboard = tk.Frame(self.view_host, bg=BG_CANVAS)
        self.view_dashboard.grid(row=0, column=0, sticky="nsew")
        self._build_dashboard_view(self.view_dashboard)

        self.view_fleet = tk.Frame(self.view_host, bg=BG_CANVAS)
        self.view_fleet.grid(row=0, column=0, sticky="nsew")
        self._build_fleet_view(self.view_fleet)

        self.view_health = tk.Frame(self.view_host, bg=BG_CANVAS)
        self.view_health.grid(row=0, column=0, sticky="nsew")
        self._build_health_view(self.view_health)

        self.view_history = tk.Frame(self.view_host, bg=BG_CANVAS)
        self.view_history.grid(row=0, column=0, sticky="nsew")
        self._build_history_view(self.view_history)

    def _build_dashboard_view(self, parent: tk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        # Toolbar Card
        toolbar = make_card(parent, padx=14, pady=10, bg=BG_SURFACE)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        toolbar.grid_columnconfigure(0, weight=1)

        row1 = tk.Frame(toolbar, bg=BG_SURFACE)
        row1.grid(row=0, column=0, sticky="ew")

        self.btn_run = make_button(row1, "Run All", self._on_run_all, variant="primary", padx=14, pady=6)
        self.btn_run.pack(side="left", padx=(0, 6))

        self.btn_check_only = make_button(row1, "Check Only", self._on_check_only, padx=12, pady=6)
        self.btn_check_only.pack(side="left", padx=(0, 6))

        self.btn_run_selected = make_button(row1, "Run Selected", self._on_run_selected, padx=12, pady=6)
        self.btn_run_selected.configure(state="disabled")
        self.btn_run_selected.pack(side="left", padx=(0, 6))

        self.btn_test_conn = make_button(row1, "Test Connection", self._on_test_connection, padx=12, pady=6)
        self.btn_test_conn.configure(state="disabled")
        self.btn_test_conn.pack(side="left", padx=(0, 6))

        self.btn_stop = make_button(row1, "Stop", self._on_stop, padx=12, pady=6)
        self.btn_stop.configure(state="disabled")
        self.btn_stop.pack(side="left")

        group_box = tk.Frame(row1, bg=BG_SURFACE)
        group_box.pack(side="right")
        tk.Label(group_box, text="Group:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.combo_group_filter = ttk.Combobox(
            group_box,
            textvariable=self.var_group_filter,
            values=["All Groups"],
            state="readonly",
            style="Modern.TCombobox",
            width=16,
        )
        self.combo_group_filter.pack(side="left", padx=(0, 6))
        self.combo_group_filter.bind("<<ComboboxSelected>>", lambda _e: self._on_group_filter_changed())

        self.btn_manage_groups = make_button(
            group_box, "Groups", self._on_manage_groups, padx=10, pady=5
        )
        self.btn_manage_groups.pack(side="left")

        row2 = tk.Frame(toolbar, bg=BG_SURFACE)
        row2.grid(row=1, column=0, sticky="ew", pady=(8, 0))

        self.btn_add = make_button(row2, "+ Add Server", self._on_add_server, padx=12, pady=5)
        self.btn_add.pack(side="left", padx=(0, 6))

        self.btn_import_ssh = make_button(
            row2, "Import SSH Config", self._on_import_ssh_config, padx=12, pady=5
        )
        self.btn_import_ssh.pack(side="left", padx=(0, 6))

        self.btn_edit = make_button(row2, "Edit", self._on_edit_server, padx=12, pady=5)
        self.btn_edit.configure(state="disabled")
        self.btn_edit.pack(side="left", padx=(0, 6))

        self.btn_delete = make_button(row2, "Delete", self._on_delete_server, padx=12, pady=5)
        self.btn_delete.configure(state="disabled")
        self.btn_delete.pack(side="left")

        self.btn_reboot = make_button(
            row2, "Reboot Selected", self._on_reboot_selected, variant="danger", padx=12, pady=5
        )
        self.btn_reboot.configure(state="disabled")
        self.btn_reboot.pack(side="right")

        self.btn_rolling_reboot = make_button(
            row2, "Rolling Reboot", self._on_rolling_reboot, variant="secondary", padx=12, pady=5
        )
        self.btn_rolling_reboot.configure(state="disabled")
        self.btn_rolling_reboot.pack(side="right", padx=(0, 6))

        row3 = tk.Frame(toolbar, bg=BG_SURFACE)
        row3.grid(row=2, column=0, sticky="ew", pady=(8, 0))

        tk.Label(row3, text="Search:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.entry_server_search = make_entry(row3, self.var_server_search, width=24)
        self.entry_server_search.pack(side="left", ipady=3, padx=(0, 14))
        self.entry_server_search.bind("<KeyRelease>", lambda _e: self._reload_servers_table())

        tk.Label(row3, text="Status:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.combo_status_filter = ttk.Combobox(
            row3,
            textvariable=self.var_status_filter,
            values=("All", "Needs Reboot", "Failed", "Up to date", "Updates Available", "Pending"),
            state="readonly",
            style="Modern.TCombobox",
            width=18,
        )
        self.combo_status_filter.pack(side="left")
        self.combo_status_filter.bind("<<ComboboxSelected>>", lambda _e: self._reload_servers_table())

        tk.Label(
            row3,
            text="Tip: Ctrl/Shift+Click to multi-select servers",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
        ).pack(side="right")

        # Resizable Paned Split (Servers Table + Live Terminal)
        paned = tk.PanedWindow(
            parent,
            orient="vertical",
            bg=BG_CANVAS,
            sashwidth=7,
            sashrelief="flat",
            bd=0,
        )
        paned.grid(row=1, column=0, sticky="nsew")

        # Top Pane: Servers Table
        table_card = make_card(paned, padx=12, pady=10, bg=BG_SURFACE)
        table_card.grid_rowconfigure(1, weight=1)
        table_card.grid_columnconfigure(0, weight=1)

        tk.Label(
            table_card,
            text="Configured Servers",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", pady=(0, 6))

        tree_wrap = tk.Frame(table_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        tree_wrap.grid(row=1, column=0, sticky="nsew")
        tree_wrap.grid_rowconfigure(0, weight=1)
        tree_wrap.grid_columnconfigure(0, weight=1)

        cols = ("alias", "group", "distro", "enabled", "status", "updates", "reboot", "last_run")
        self.tree = ttk.Treeview(
            tree_wrap,
            columns=cols,
            show="headings",
            style="Modern.Treeview",
            selectmode="extended",
        )
        headings = [
            ("alias", "Alias", 130, 95, "w", False),
            ("group", "Group", 100, 75, "w", False),
            ("distro", "Distro", 105, 85, "w", False),
            ("enabled", "Auto", 55, 50, "center", False),
            ("status", "Status", 205, 140, "w", True),
            ("updates", "Updates", 105, 85, "w", False),
            ("reboot", "Reboot Required", 185, 130, "w", True),
            ("last_run", "Last Run", 140, 120, "w", False),
        ]
        for col_id, text, width, minw, anchor, stretch in headings:
            self.tree.heading(col_id, text=text, anchor=anchor)
            self.tree.column(col_id, width=width, minwidth=minw, anchor=anchor, stretch=stretch)

        self._configure_tree_tags(self.tree)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._refresh_buttons())
        self.tree.bind("<Double-1>", lambda _e: self._on_edit_server())

        tree_scroll = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview, style="Vertical.TScrollbar")
        tree_scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=tree_scroll.set)

        # Bottom Pane: Live Terminal
        term_card = make_card(paned, padx=12, pady=10, bg=BG_SURFACE)
        term_card.grid_rowconfigure(1, weight=1)
        term_card.grid_columnconfigure(0, weight=1)

        term_hdr = tk.Frame(term_card, bg=BG_SURFACE)
        term_hdr.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        tk.Label(term_hdr, text="Live Output", bg=BG_SURFACE, fg=FG_PRIMARY, font=FONT_SECTION).pack(
            side="left"
        )
        make_button(term_hdr, "Clear", self._on_clear_log, variant="ghost", padx=10, pady=3).pack(
            side="right"
        )
        make_button(
            term_hdr,
            "Copy",
            lambda: self._copy_text_widget(self.log_text),
            variant="ghost",
            padx=10,
            pady=3,
        ).pack(side="right", padx=(0, 6))

        term_wrap = tk.Frame(term_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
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

        term_scroll = ttk.Scrollbar(
            term_wrap, orient="vertical", command=self.log_text.yview, style="Vertical.TScrollbar"
        )
        term_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=term_scroll.set)

        self.log_text.tag_configure("info", foreground=FG_INFO)
        self.log_text.tag_configure("success", foreground=FG_SUCCESS)
        self.log_text.tag_configure("warning", foreground=FG_WARNING)
        self.log_text.tag_configure("error", foreground=FG_ERROR)
        self.log_text.tag_configure("normal", foreground="#e2e8f0")

        paned.add(table_card, minsize=180, stretch="always")
        paned.add(term_card, minsize=160, stretch="always")

    def _build_history_view(self, parent: tk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        bar = make_card(parent, padx=14, pady=10, bg=BG_SURFACE)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        tk.Label(bar, text="Server:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 8)
        )
        self.combo_history_filter = ttk.Combobox(
            bar,
            textvariable=self.var_history_filter,
            state="readonly",
            style="Modern.TCombobox",
            width=22,
            values=["All"],
        )
        self.combo_history_filter.pack(side="left", padx=(0, 8))
        self.combo_history_filter.bind("<<ComboboxSelected>>", lambda _e: self._refresh_history_tab())

        make_button(bar, "Refresh", self._refresh_history_tab, padx=12, pady=5).pack(
            side="left", padx=(0, 12)
        )
        tk.Label(bar, text="Search:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.entry_history_search = make_entry(bar, self.var_history_search, width=22)
        self.entry_history_search.pack(side="left", ipady=3, padx=(0, 12))
        self.entry_history_search.bind("<KeyRelease>", lambda _e: self._refresh_history_tab())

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
        self.history_tree = ttk.Treeview(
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
            self.history_tree.heading(col_id, text=text, anchor=anchor)
            self.history_tree.column(col_id, width=width, minwidth=minw, anchor=anchor, stretch=stretch)

        self._configure_tree_tags(self.history_tree)
        self.history_tree.grid(row=0, column=0, sticky="nsew")
        self.history_tree.bind("<<TreeviewSelect>>", self._on_select_history_row)

        hscroll = ttk.Scrollbar(
            hist_wrap, orient="vertical", command=self.history_tree.yview, style="Vertical.TScrollbar"
        )
        hscroll.grid(row=0, column=1, sticky="ns")
        self.history_tree.configure(yscrollcommand=hscroll.set)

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
            lambda: self._copy_text_widget(self.history_detail_text),
            variant="ghost",
            padx=10,
            pady=3,
        ).pack(side="right")

        detail_wrap = tk.Frame(detail_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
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

        dscroll = ttk.Scrollbar(
            detail_wrap,
            orient="vertical",
            command=self.history_detail_text.yview,
            style="Vertical.TScrollbar",
        )
        dscroll.grid(row=0, column=1, sticky="ns")
        self.history_detail_text.configure(yscrollcommand=dscroll.set)

        paned.add(hist_card, minsize=180, stretch="always")
        paned.add(detail_card, minsize=180, stretch="always")

    def _build_fleet_view(self, parent: tk.Frame) -> None:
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
        self.combo_fleet_snippet = ttk.Combobox(
            r1,
            textvariable=self.var_fleet_snippet,
            state="readonly",
            style="Modern.TCombobox",
            width=24,
        )
        self.combo_fleet_snippet.pack(side="left", padx=(0, 6))
        self.combo_fleet_snippet.bind("<<ComboboxSelected>>", lambda _e: self._on_fleet_snippet_selected())

        make_button(r1, "Save Snippet", self._on_save_fleet_snippet, padx=10, pady=4).pack(
            side="left", padx=(0, 6)
        )
        make_button(r1, "Delete Snippet", self._on_delete_fleet_snippet, padx=10, pady=4).pack(
            side="left", padx=(0, 14)
        )

        tk.Label(r1, text="Scope:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.combo_fleet_scope = ttk.Combobox(
            r1,
            textvariable=self.var_fleet_scope,
            values=("Current Group (Enabled)", "Selected on Dashboard"),
            state="readonly",
            style="Modern.TCombobox",
            width=22,
        )
        self.combo_fleet_scope.pack(side="left")

        r2 = tk.Frame(bar, bg=BG_SURFACE)
        r2.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        r2.grid_columnconfigure(1, weight=1)

        tk.Label(r2, text="Command:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=0, column=0, padx=(0, 8)
        )
        self.entry_fleet_cmd = make_entry(r2, self.var_fleet_cmd, width=24)
        self.entry_fleet_cmd.grid(row=0, column=1, sticky="ew", ipady=4, padx=(0, 10))
        self.entry_fleet_cmd.bind("<Return>", lambda _e: self._on_run_fleet_command())

        tk.Checkbutton(
            r2,
            text="Use sudo",
            variable=self.var_fleet_sudo,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=0, column=2, padx=(0, 10))

        self.btn_fleet_run = make_button(
            r2, "Run Command", self._on_run_fleet_command, variant="primary", padx=14, pady=5
        )
        self.btn_fleet_run.grid(row=0, column=3, padx=(0, 6))

        make_button(r2, "Export Output", self._on_export_fleet_output, padx=12, pady=5).grid(
            row=0, column=4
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

        res_card = make_card(paned, padx=12, pady=10, bg=BG_SURFACE)
        res_card.grid_rowconfigure(0, weight=1)
        res_card.grid_columnconfigure(0, weight=1)

        res_wrap = tk.Frame(res_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        res_wrap.grid(row=0, column=0, sticky="nsew")
        res_wrap.grid_rowconfigure(0, weight=1)
        res_wrap.grid_columnconfigure(0, weight=1)

        fcols = ("alias", "status", "exit_code", "duration", "preview")
        self.fleet_tree = ttk.Treeview(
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
            self.fleet_tree.heading(col_id, text=text, anchor=anchor)
            self.fleet_tree.column(col_id, width=width, minwidth=minw, anchor=anchor, stretch=stretch)

        self._configure_tree_tags(self.fleet_tree)
        self.fleet_tree.grid(row=0, column=0, sticky="nsew")
        self.fleet_tree.bind("<<TreeviewSelect>>", self._on_select_fleet_row)

        fscroll = ttk.Scrollbar(
            res_wrap, orient="vertical", command=self.fleet_tree.yview, style="Vertical.TScrollbar"
        )
        fscroll.grid(row=0, column=1, sticky="ns")
        self.fleet_tree.configure(yscrollcommand=fscroll.set)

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
            lambda: self._copy_text_widget(self.fleet_output_text),
            variant="ghost",
            padx=10,
            pady=3,
        ).pack(side="right")
        make_button(
            ohdr,
            "Show All",
            self._show_all_fleet_outputs,
            variant="ghost",
            padx=10,
            pady=3,
        ).pack(side="right", padx=(0, 6))

        out_wrap = tk.Frame(out_card, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        out_wrap.grid(row=1, column=0, sticky="nsew")
        out_wrap.grid_rowconfigure(0, weight=1)
        out_wrap.grid_columnconfigure(0, weight=1)

        self.fleet_output_text = tk.Text(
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
        self.fleet_output_text.grid(row=0, column=0, sticky="nsew")

        oscroll = ttk.Scrollbar(
            out_wrap, orient="vertical", command=self.fleet_output_text.yview, style="Vertical.TScrollbar"
        )
        oscroll.grid(row=0, column=1, sticky="ns")
        self.fleet_output_text.configure(yscrollcommand=oscroll.set)

        paned.add(res_card, minsize=170, stretch="always")
        paned.add(out_card, minsize=170, stretch="always")
        self._reload_fleet_snippets()

    def _build_health_view(self, parent: tk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        bar = make_card(parent, padx=14, pady=10, bg=BG_SURFACE)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        self.btn_health_scan = make_button(
            bar, "Scan Health Now", self._on_scan_health, variant="primary", padx=14, pady=6
        )
        self.btn_health_scan.pack(side="left", padx=(0, 8))

        make_button(bar, "Export Inventory CSV", self._on_export_health_csv, padx=12, pady=6).pack(
            side="left"
        )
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
        self.health_tree = ttk.Treeview(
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
            self.health_tree.heading(col_id, text=text, anchor=anchor)
            self.health_tree.column(col_id, width=width, minwidth=minw, anchor=anchor, stretch=stretch)

        self._configure_tree_tags(self.health_tree)
        self.health_tree.grid(row=0, column=0, sticky="nsew")

        scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.health_tree.yview, style="Vertical.TScrollbar")
        scroll.grid(row=0, column=1, sticky="ns")
        self.health_tree.configure(yscrollcommand=scroll.set)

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

    def _switch_view(self, view_name: str) -> None:
        self.active_view = view_name
        nav_buttons = {
            "dashboard": (self.view_dashboard, self.btn_nav_dash),
            "fleet": (self.view_fleet, self.btn_nav_fleet),
            "health": (self.view_health, self.btn_nav_health),
            "history": (self.view_history, self.btn_nav_hist),
        }
        if view_name == "history":
            self._refresh_history_tab()
        elif view_name == "fleet":
            self._reload_fleet_snippets()

        for key, (frame, btn) in nav_buttons.items():
            if key == view_name:
                frame.tkraise()
                btn.configure(bg=NAV_ACTIVE, fg=FG_PRIMARY)
                btn._base_bg = NAV_ACTIVE  # type: ignore[attr-defined]
            else:
                btn.configure(bg=BG_RAIL, fg=FG_SECONDARY)
                btn._base_bg = BG_RAIL  # type: ignore[attr-defined]

    def _copy_text_widget(self, widget: tk.Text) -> None:
        content = widget.get("1.0", tk.END).strip()
        if not content:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(content)
        self._set_banner("Copied output to clipboard.", BG_SURFACE, FG_INFO, ACCENT_INFO)

    def _set_banner(self, text: str, bg: str, fg: str, strip: str = ACCENT_INFO) -> None:
        self.banner_card.configure(bg=bg)
        self.banner_strip.configure(bg=strip)
        self.status_banner.configure(text=text, bg=bg, fg=fg)

    def _update_kpis(self) -> None:
        all_servers = self.db.list_servers(only_enabled=False)
        total = len(all_servers)
        uptodate = 0
        reboot = 0
        failed = 0
        for srv in all_servers:
            if srv.last_reboot_required:
                reboot += 1
            if srv.last_status in ("error", "reboot_failed"):
                failed += 1
            elif srv.last_status in ("up_to_date", "upgraded", "reboot_initiated"):
                uptodate += 1
        self.kpi_vars["total"].set(str(total))
        self.kpi_vars["uptodate"].set(str(uptodate))
        self.kpi_vars["reboot"].set(str(reboot))
        self.kpi_vars["failed"].set(str(failed))

    def _on_group_filter_changed(self) -> None:
        selected_group = self.var_group_filter.get()
        self.btn_run.configure(text="Run All" if selected_group == "All Groups" else "Run Group")
        self._reload_servers_table()

    def _reload_servers_table(self) -> None:
        groups = ["All Groups", *self.db.list_groups()]
        self.combo_group_filter.configure(values=groups)
        selected_group = self.var_group_filter.get()
        if selected_group not in groups:
            selected_group = "All Groups"
            self.var_group_filter.set("All Groups")
        self.btn_run.configure(text="Run All" if selected_group == "All Groups" else "Run Group")

        group_arg = None if selected_group == "All Groups" else selected_group
        self.servers = self.db.list_servers(only_enabled=False, group_name=group_arg)
        search_q = self.var_server_search.get().strip().lower()
        status_filter = self.var_status_filter.get()

        for item_id in self.tree.get_children():
            self.tree.delete(item_id)
        self.row_by_alias.clear()

        for srv in self.servers:
            if search_q:
                haystack = " ".join(
                    [srv.alias, srv.group_name, srv.distro, srv.notes, srv.last_status]
                ).lower()
                if search_q not in haystack:
                    continue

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

            if status_filter == "Needs Reboot" and not srv.last_reboot_required:
                continue
            if status_filter == "Failed" and tag != "error":
                continue
            if status_filter == "Up to date" and tag not in ("uptodate", "upgraded"):
                continue
            if status_filter == "Updates Available" and srv.last_status != "updates_available":
                continue
            if status_filter == "Pending" and tag != "pending":
                continue

            item_id = self.tree.insert(
                "",
                tk.END,
                values=(
                    srv.alias,
                    srv.group_name,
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

        self._update_kpis()
        if not self.servers and selected_group == "All Groups":
            self._set_banner(
                "No servers saved yet. Click '+ Add Server' or 'Import SSH Config' to get started.",
                BG_WARNING,
                FG_WARNING,
                ACCENT_WARNING,
            )
        elif not self.is_running:
            enabled_count = sum(1 for s in self.servers if s.enabled)
            self._set_banner(
                f"Showing {len(self.servers)} server(s) ({enabled_count} enabled) — ready.",
                BG_SURFACE,
                FG_SECONDARY,
                ACCENT_INFO,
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
        search_q = self.var_history_search.get().strip().lower()
        entries = self.db.list_recent_logs(alias=alias_arg, limit=200)

        for item_id in self.history_tree.get_children():
            self.history_tree.delete(item_id)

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
                pkg_preview = ", ".join(entry.packages[:2])
                if len(entry.packages) > 2:
                    pkg_preview += f" (+{len(entry.packages) - 2} more)"
            else:
                pkg_preview = "-"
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
                    pkg_preview,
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
        if entry.packages:
            header_lines.append(f"Updated / Available Packages ({len(entry.packages)}):")
            for pkg_line in entry.packages:
                header_lines.append(f"  - {pkg_line}")
        header_lines.append("-" * 72)
        full_text = "\n".join(header_lines) + "\n" + (entry.output_log or "(no output captured)")

        self.history_detail_text.configure(state="normal")
        self.history_detail_text.delete("1.0", tk.END)
        self.history_detail_text.insert("1.0", full_text)
        self.history_detail_text.configure(state="disabled")

    def _on_export_logs(self, fmt: str) -> None:
        selected_filter = self.var_history_filter.get()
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
            self._refresh_history_tab()
            self._set_banner(
                f"Deleted {deleted} log record(s) older than {days} day(s).",
                BG_SURFACE,
                FG_INFO,
                ACCENT_INFO,
            )
        except Exception as exc:
            messagebox.showerror("Cleanup Failed", str(exc))

    def _append_log(self, text: str, tag: str = "normal") -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert(tk.END, text, tag)
        self.log_text.see(tk.END)
        self.log_text.configure(state="disabled")

    def _on_clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state="disabled")

    def _selected_servers(self) -> list[ServerTarget]:
        sel = self.tree.selection()
        if not sel:
            return []
        by_alias = {s.alias: s for s in self.servers}
        picked: list[ServerTarget] = []
        for item_id in sel:
            values = self.tree.item(item_id, "values")
            if values:
                srv = by_alias.get(str(values[0]))
                if srv is not None:
                    picked.append(srv)
        return picked

    def _selected_server(self) -> ServerTarget | None:
        picked = self._selected_servers()
        return picked[0] if len(picked) == 1 else None

    def _refresh_buttons(self) -> None:
        if self.is_running:
            for btn in (
                self.btn_run,
                self.btn_check_only,
                self.btn_run_selected,
                self.btn_test_conn,
                self.btn_manage_groups,
                self.btn_import_ssh,
                self.btn_add,
                self.btn_edit,
                self.btn_delete,
                self.btn_reboot,
                self.btn_rolling_reboot,
                self.btn_fleet_run,
                self.btn_health_scan,
            ):
                btn.configure(state="disabled")
            self.btn_stop.configure(state="normal")
            self.combo_parallel.configure(state="disabled")
            self.combo_group_filter.configure(state="disabled")
        else:
            self.btn_run.configure(state="normal")
            self.btn_check_only.configure(state="normal")
            self.btn_stop.configure(state="disabled")
            self.combo_parallel.configure(state="readonly")
            self.combo_group_filter.configure(state="readonly")
            self.btn_manage_groups.configure(state="normal")
            self.btn_import_ssh.configure(state="normal")
            self.btn_add.configure(state="normal")
            self.btn_fleet_run.configure(state="normal")
            self.btn_health_scan.configure(state="normal")
            selected_list = self._selected_servers()
            single_selected = selected_list[0] if len(selected_list) == 1 else None
            single_state = "normal" if single_selected else "disabled"
            self.btn_run_selected.configure(state="normal" if selected_list else "disabled")
            self.btn_test_conn.configure(state=single_state)
            self.btn_edit.configure(state=single_state)
            self.btn_delete.configure(state=single_state)
            can_reboot = bool(
                single_selected
                and (
                    (single_selected.alias in self.run_results and self.run_results[single_selected.alias].reboot_required)
                    or single_selected.last_reboot_required
                )
            )
            self.btn_reboot.configure(state="normal" if can_reboot else "disabled")
            any_reboot = any(
                (s.alias in self.run_results and self.run_results[s.alias].reboot_required)
                or s.last_reboot_required
                for s in self.servers
            )
            self.btn_rolling_reboot.configure(state="normal" if any_reboot else "disabled")

    def _start_update_check(self) -> None:
        def check_worker() -> None:
            info = check_latest_release_info(APP_VERSION)
            if info is not None:
                self.ui_queue.put(("update_available", info))

        threading.Thread(target=check_worker, daemon=True).start()

    def _on_update_badge_click(self) -> None:
        release = self.available_release
        if release is None or self.is_downloading_update:
            return
        if not release.asset_url or not release.checksums_url:
            webbrowser.open(release.html_url)
            return

        action_note = (
            "and launch the installer automatically"
            if sys.platform == "win32"
            else "into your local updates folder"
        )
        choice = messagebox.askyesnocancel(
            f"Update Available ({release.tag})",
            f"A new version ({release.tag}) is available.\n\n"
            f"Click 'Yes' to download '{release.asset_name}', verify its SHA-256 checksum, {action_note}.\n"
            f"Click 'No' to open the release page in your browser instead.",
            parent=self.root,
        )
        if choice is None:
            return
        if not choice:
            webbrowser.open(release.html_url)
            return

        self.is_downloading_update = True
        self.lbl_update_badge.configure(text="Downloading...")
        self._set_banner(
            f"Downloading {release.asset_name} ({release.tag})...",
            BG_INFO,
            FG_INFO,
            ACCENT_INFO,
        )

        def download_worker() -> None:
            def on_prog(done: int, total: int) -> None:
                self.ui_queue.put(("self_update_progress", done, total))

            try:
                verified_path = download_and_verify_release(
                    release,
                    resolve_data_dir() / "updates",
                    on_progress=on_prog,
                )
                self.ui_queue.put(("self_update_done", verified_path))
            except Exception as exc:
                self.ui_queue.put(("self_update_error", str(exc)))

        threading.Thread(target=download_worker, daemon=True).start()

    def _on_open_schedule(self) -> None:
        dlg = ScheduleDialog(self.root, self.db, self.db.list_groups())
        self.root.wait_window(dlg)

    def _on_open_settings(self) -> None:
        dlg = SettingsDialog(self.root, self.db)
        self.root.wait_window(dlg)
        if getattr(dlg, "profile_imported", False):
            self._reload_servers_table()

    def _on_manage_groups(self) -> None:
        if self.is_running:
            return
        dlg = ManageGroupsDialog(self.root, self.db)
        self.root.wait_window(dlg)
        self._reload_servers_table()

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

        existing_aliases = {s.alias for s in self.db.list_servers(only_enabled=False)}
        dlg = ImportSshConfigDialog(
            self.root,
            discovered=discovered,
            existing_aliases=existing_aliases,
            existing_groups=self.db.list_groups(),
        )
        self.root.wait_window(dlg)
        if not dlg.result:
            return

        added = 0
        for alias, sudo_pw, distro_key, group_name in dlg.result:
            try:
                self.db.add_server(
                    alias=alias,
                    sudo_password=sudo_pw,
                    enabled=True,
                    distro=distro_key,
                    group_name=group_name,
                )
                added += 1
            except ValueError:
                continue
        self._reload_servers_table()
        if added > 0:
            self._append_log(f"[IMPORT] Added {added} server(s) from ~/.ssh/config.\n", "info")

    def _on_add_server(self) -> None:
        if self.is_running:
            return
        dlg = ServerDialog(self.root, existing=None, existing_groups=self.db.list_groups())
        self.root.wait_window(dlg)
        if dlg.result is None:
            return
        res = dlg.result
        try:
            self.db.add_server(
                alias=res.alias,
                sudo_password=res.sudo_password or "",
                enabled=res.enabled,
                notes=res.notes,
                distro=res.distro,
                group_name=res.group_name,
                autoremove=res.autoremove,
                security_only=res.security_only,
                health_check_cmd=res.health_check_cmd,
                pre_update_cmd=res.pre_update_cmd,
                exclude_packages=res.exclude_packages,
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
        dlg = ServerDialog(self.root, existing=selected, existing_groups=self.db.list_groups())
        self.root.wait_window(dlg)
        if dlg.result is None:
            return
        res = dlg.result
        try:
            self.db.update_server(
                server_id=selected.id,
                alias=res.alias,
                sudo_password=res.sudo_password,
                enabled=res.enabled,
                notes=res.notes,
                distro=res.distro,
                group_name=res.group_name,
                autoremove=res.autoremove,
                security_only=res.security_only,
                health_check_cmd=res.health_check_cmd,
                pre_update_cmd=res.pre_update_cmd,
                exclude_packages=res.exclude_packages,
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

    def _filtered_enabled_targets(self) -> list[ServerTarget]:
        selected_group = self.var_group_filter.get()
        group_arg = None if selected_group == "All Groups" else selected_group
        return self.db.list_servers(only_enabled=True, group_name=group_arg)

    def _confirm_maintenance_override(self) -> bool:
        allowed, reason = is_within_window(load_maintenance_window(self.db))
        if allowed:
            return True
        return messagebox.askyesno(
            "Outside Maintenance Window",
            f"{reason}\n\nRun updates manually anyway?",
            parent=self.root,
        )

    def _on_run_all(self) -> None:
        if self.is_running:
            return
        targets = self._filtered_enabled_targets()
        if not targets:
            self._set_banner(
                "No enabled servers in the current view. Click '+ Add Server' or 'Import SSH Config'.",
                BG_WARNING,
                FG_WARNING,
                ACCENT_WARNING,
            )
            self._append_log("\n[INFO] No enabled servers to run.\n", "warning")
            return
        if not self._confirm_maintenance_override():
            return
        self._start_batch(targets, check_only=False)

    def _on_check_only(self) -> None:
        if self.is_running:
            return
        targets = self._filtered_enabled_targets()
        if not targets:
            self._set_banner(
                "No enabled servers in the current view. Click '+ Add Server' or 'Import SSH Config'.",
                BG_WARNING,
                FG_WARNING,
                ACCENT_WARNING,
            )
            self._append_log("\n[INFO] No enabled servers to check.\n", "warning")
            return
        self._start_batch(targets, check_only=True)

    def _on_run_selected(self) -> None:
        if self.is_running:
            return
        selected_list = self._selected_servers()
        if not selected_list:
            return
        if not self._confirm_maintenance_override():
            return
        self._start_batch(selected_list, check_only=False)

    def _on_test_connection(self) -> None:
        if self.is_running:
            return
        selected = self._selected_server()
        if selected is None:
            return

        self.cancel_event.clear()
        self.is_running = True
        self._refresh_buttons()
        self._set_banner(f"Testing SSH & sudo connection to {selected.alias}...", BG_INFO, FG_INFO, ACCENT_INFO)
        self._append_log(f"\n=== Testing connection to {selected.alias} ===\n", "info")

        row_id = self.row_by_alias.get(selected.alias)
        if row_id:
            vals = list(self.tree.item(row_id, "values"))
            vals[4] = "Testing connection..."
            self.tree.item(row_id, values=tuple(vals), tags=("running",))

        def worker() -> None:
            ok, msg, detected = self.runner.test_connection(
                target=selected,
                on_output=lambda line: self.ui_queue.put(("log", scrub_secret(line, selected.sudo_password), "normal")),
                cancel_event=self.cancel_event,
            )
            self.ui_queue.put(("test_done", selected.alias, ok, msg, detected))

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()

    def _start_batch(self, targets: list[ServerTarget], check_only: bool = False) -> None:
        self._switch_view("dashboard")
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

        mode_label = "check-only" if check_only else "update"
        self._set_banner(
            f"Starting {mode_label} for {total} server(s) (parallel={workers})...",
            BG_INFO,
            FG_INFO,
            ACCENT_INFO,
        )
        self._append_log(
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

        self.worker_thread = threading.Thread(target=coordinator, daemon=True)
        self.worker_thread.start()

    def _on_stop(self) -> None:
        if self.is_running:
            self.cancel_event.set()
            self.runner.terminate_active()
            self._set_banner("Stopping active operations...", BG_WARNING, FG_WARNING, ACCENT_WARNING)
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
        self._set_banner(f"Rebooting {selected.alias}...", BG_WARNING, FG_WARNING, ACCENT_WARNING)
        self._append_log(f"\n=== Rebooting {selected.alias} ===\n", "warning")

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

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()

    def _on_rolling_reboot(self) -> None:
        if self.is_running:
            return
        selected_list = self._selected_servers()
        pool = selected_list if selected_list else self.servers
        reboot_targets = [
            s
            for s in pool
            if (s.alias in self.run_results and self.run_results[s.alias].reboot_required)
            or s.last_reboot_required
        ]
        if not reboot_targets and selected_list:
            reboot_targets = [
                s
                for s in self.servers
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
        self.is_running = True
        self._refresh_buttons()
        self._set_banner(
            f"Starting rolling reboot for {len(reboot_targets)} server(s)...",
            BG_WARNING,
            FG_WARNING,
            ACCENT_WARNING,
        )
        self._append_log(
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

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()

    def _handle_server_stage(self, idx: int, alias: str, total: int, stage: str) -> None:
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

        row_id = self.row_by_alias.get(alias)
        if row_id:
            vals = list(self.tree.item(row_id, "values"))
            vals[4] = label
            self.tree.item(row_id, values=tuple(vals), tags=("running",))

    def _handle_server_done(self, result: ServerRunResult, finished_at: str) -> None:
        self.run_results[result.alias] = result
        row_id = self.row_by_alias.get(result.alias)
        current_vals = self.tree.item(row_id, "values") if row_id else None
        group_label = str(current_vals[1]) if current_vals else "General"
        distro_label = str(current_vals[2]) if current_vals else "Auto"
        enabled_label = str(current_vals[3]) if current_vals else "Yes"

        if result.cancelled:
            if row_id:
                self.tree.item(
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
            self._append_log(f"[{result.alias}] Cancelled.\n", "warning")
            self._refresh_history_tab()
            self._update_kpis()
            return

        if not result.success:
            if row_id:
                self.tree.item(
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
            self._append_log(f"[{result.alias}] ERROR: {result.error_message}\n", "error")
            self._refresh_history_tab()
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
        self._refresh_history_tab()
        self._update_kpis()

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
            self._append_log(f"\n=== {summary} ===\n", "info")

        selected_group = self.var_group_filter.get()
        group_arg = None if selected_group == "All Groups" else selected_group
        self.servers = self.db.list_servers(only_enabled=False, group_name=group_arg)
        self._update_kpis()
        self._refresh_history_tab()
        self._refresh_buttons()

        if not cancelled and self.run_results:
            cfg = load_notification_config(self.db)
            if cfg.desktop_enabled or cfg.webhook_type != "none":
                snapshot = list(self.run_results.values())
                threading.Thread(
                    target=lambda: notify_batch_summary(cfg, snapshot, check_only=check_only),
                    daemon=True,
                ).start()

    def _handle_test_done(self, alias: str, ok: bool, msg: str, _detected: str) -> None:
        self.is_running = False
        row_id = self.row_by_alias.get(alias)
        if row_id:
            vals = list(self.tree.item(row_id, "values"))
            vals[4] = "Connection OK" if ok else f"Test failed: {msg}"
            self.tree.item(row_id, values=tuple(vals), tags=("uptodate" if ok else "error",))

        if ok:
            self._set_banner(f"[{alias}] {msg}", BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
            self._append_log(f"[{alias}] {msg}\n", "success")
        else:
            self._set_banner(f"[{alias}] {msg}", BG_ERROR, FG_ERROR, ACCENT_ERROR)
            self._append_log(f"[{alias}] ERROR: {msg}\n", "error")

        self._refresh_buttons()

    def _handle_reboot_done(self, alias: str, ok: bool, msg: str, finished_at: str) -> None:
        self.is_running = False
        row_id = self.row_by_alias.get(alias)
        if row_id:
            vals = list(self.tree.item(row_id, "values"))
            if ok:
                vals[4] = "Reboot initiated"
                vals[6] = "No"
                vals[7] = finished_at
                self.tree.item(row_id, values=tuple(vals), tags=("uptodate",))
                if alias in self.run_results:
                    self.run_results[alias].reboot_required = False
            else:
                vals[4] = f"Reboot failed: {msg}"
                vals[7] = finished_at
                self.tree.item(row_id, values=tuple(vals), tags=("error",))

        if ok:
            self._set_banner(msg, BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
            self._append_log(f"\n[REBOOT] {msg}\n", "success")
        else:
            self._set_banner(f"Reboot failed: {msg}", BG_ERROR, FG_ERROR, ACCENT_ERROR)
            self._append_log(f"\n[ERROR] {msg}\n", "error")

        selected_group = self.var_group_filter.get()
        group_arg = None if selected_group == "All Groups" else selected_group
        self.servers = self.db.list_servers(only_enabled=False, group_name=group_arg)
        self._update_kpis()
        self._refresh_history_tab()
        self._refresh_buttons()

    def _handle_rolling_reboot_item_done(self, alias: str, ok: bool, msg: str, finished_at: str) -> None:
        row_id = self.row_by_alias.get(alias)
        if row_id:
            vals = list(self.tree.item(row_id, "values"))
            if ok:
                vals[4] = "Back online"
                vals[6] = "No"
                vals[7] = finished_at
                self.tree.item(row_id, values=tuple(vals), tags=("uptodate",))
                if alias in self.run_results:
                    self.run_results[alias].reboot_required = False
            else:
                vals[4] = f"Reboot failed: {msg}"
                vals[7] = finished_at
                self.tree.item(row_id, values=tuple(vals), tags=("error",))

    def _handle_rolling_reboot_all_done(self, outcomes: list[tuple[str, bool, str]], total: int) -> None:
        self.is_running = False
        succeeded = sum(1 for _a, ok, _m in outcomes if ok)
        failed = sum(1 for _a, ok, _m in outcomes if not ok)
        summary = f"Rolling reboot finished: {succeeded}/{total} online | {failed} failed"
        if failed > 0:
            self._set_banner(summary, BG_ERROR, FG_ERROR, ACCENT_ERROR)
            self._append_log(f"\n=== {summary} ===\n", "error")
        else:
            self._set_banner(summary, BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
            self._append_log(f"\n=== {summary} ===\n", "success")

        selected_group = self.var_group_filter.get()
        group_arg = None if selected_group == "All Groups" else selected_group
        self.servers = self.db.list_servers(only_enabled=False, group_name=group_arg)
        self._update_kpis()
        self._refresh_history_tab()
        self._refresh_buttons()

    def _reload_fleet_snippets(self) -> None:
        self.fleet_snippets = self.db.list_snippets()
        names = [s.name for s in self.fleet_snippets]
        self.combo_fleet_snippet.configure(values=names)
        if names and self.var_fleet_snippet.get() not in names:
            self.var_fleet_snippet.set(names[0])
            self._on_fleet_snippet_selected()

    def _on_fleet_snippet_selected(self) -> None:
        name = self.var_fleet_snippet.get().strip()
        for snip in self.fleet_snippets:
            if snip.name == name:
                self.var_fleet_cmd.set(snip.command)
                self.var_fleet_sudo.set(snip.use_sudo)
                return

    def _on_save_fleet_snippet(self) -> None:
        cmd_text = self.var_fleet_cmd.get().strip()
        if not cmd_text:
            messagebox.showerror("Validation Error", "Enter a command before saving a snippet.", parent=self.root)
            return
        name = simpledialog.askstring(
            "Save Command Snippet",
            "Snippet name:",
            initialvalue=self.var_fleet_snippet.get() or "",
            parent=self.root,
        )
        if name is None or not name.strip():
            return
        try:
            self.db.save_snippet(name.strip(), cmd_text, use_sudo=bool(self.var_fleet_sudo.get()))
            self.var_fleet_snippet.set(name.strip())
            self._reload_fleet_snippets()
            self._set_banner(f"Saved Fleet Console snippet '{name.strip()}'.", BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
        except Exception as exc:
            messagebox.showerror("Cannot Save Snippet", str(exc), parent=self.root)

    def _on_delete_fleet_snippet(self) -> None:
        name = self.var_fleet_snippet.get().strip()
        if not name:
            return
        if not messagebox.askyesno("Delete Snippet", f"Delete saved snippet '{name}'?", parent=self.root):
            return
        self.db.delete_snippet(name)
        self.var_fleet_snippet.set("")
        self._reload_fleet_snippets()

    def _resolve_fleet_targets(self) -> list[ServerTarget]:
        if self.var_fleet_scope.get() == "Selected on Dashboard":
            return self._selected_servers()
        return self._filtered_enabled_targets()

    def _on_run_fleet_command(self) -> None:
        if self.is_running:
            return
        cmd_text = self.var_fleet_cmd.get().strip()
        if not cmd_text:
            messagebox.showerror("Command Required", "Enter a command to execute.", parent=self.root)
            return
        targets = self._resolve_fleet_targets()
        if not targets:
            messagebox.showinfo(
                "No Targets",
                "No matching enabled or selected servers found for this scope.",
                parent=self.root,
            )
            return

        use_sudo = bool(self.var_fleet_sudo.get())
        try:
            workers = max(1, min(int(self.var_parallel.get() or "3"), len(targets)))
        except ValueError:
            workers = 1

        self.fleet_results.clear()
        for item_id in self.fleet_tree.get_children():
            self.fleet_tree.delete(item_id)
        for srv in targets:
            self.fleet_tree.insert("", tk.END, iid=srv.alias, values=(srv.alias, "Running...", "-", "-", ""), tags=("running",))

        self.cancel_event.clear()
        self.is_running = True
        self._refresh_buttons()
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

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()

    def _handle_fleet_item_done(self, res: FleetCommandResult) -> None:
        self.fleet_results[res.alias] = res
        preview = _format_fleet_preview(res.output, res.error_message)
        status = "OK" if res.success else ("Cancelled" if res.cancelled else "Failed")
        tag = "uptodate" if res.success else ("cancelled" if res.cancelled else "error")
        if self.fleet_tree.exists(res.alias):
            self.fleet_tree.item(
                res.alias,
                values=(res.alias, status, str(res.exit_code), f"{res.duration_sec:.1f}s", preview or "-"),
                tags=(tag,),
            )

    def _show_all_fleet_outputs(self) -> None:
        if not self.fleet_results:
            return
        ordered_aliases = [iid for iid in self.fleet_tree.get_children() if iid in self.fleet_results]
        for alias in self.fleet_results:
            if alias not in ordered_aliases:
                ordered_aliases.append(alias)
        sections: list[str] = []
        for alias in ordered_aliases:
            res = self.fleet_results[alias]
            hdr = f"=== {alias} (exit={res.exit_code}, {res.duration_sec:.2f}s) ==="
            body = (res.output or "").strip()
            if res.error_message:
                body = f"Error: {res.error_message}\n{body}".strip()
            sections.append(f"{hdr}\n{body or '(no output)'}")
        self.fleet_output_text.configure(state="normal")
        self.fleet_output_text.delete("1.0", tk.END)
        self.fleet_output_text.insert("1.0", "\n\n".join(sections))
        self.fleet_output_text.configure(state="disabled")

    def _handle_fleet_all_done(self, results: list[FleetCommandResult], total: int) -> None:
        self.is_running = False
        ok_cnt = sum(1 for r in results if r.success)
        fail_cnt = sum(1 for r in results if not r.success and not r.cancelled)
        summary = f"Fleet command finished: {ok_cnt}/{total} succeeded | {fail_cnt} failed"
        if fail_cnt > 0:
            self._set_banner(summary, BG_WARNING, FG_WARNING, ACCENT_WARNING)
        else:
            self._set_banner(summary, BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
        self._show_all_fleet_outputs()
        self._refresh_buttons()

    def _on_select_fleet_row(self, _event=None) -> None:
        sel = self.fleet_tree.selection()
        if not sel:
            return
        res = self.fleet_results.get(sel[0])
        if res is None:
            return
        header = f"Alias: {res.alias} | Exit Code: {res.exit_code} | Duration: {res.duration_sec:.2f}s"
        if res.error_message:
            header += f"\nError: {res.error_message}"
        body = res.output or "(no output)"
        self.fleet_output_text.configure(state="normal")
        self.fleet_output_text.delete("1.0", tk.END)
        self.fleet_output_text.insert("1.0", f"{header}\n{'-' * 72}\n{body}")
        self.fleet_output_text.configure(state="disabled")

    def _on_export_fleet_output(self) -> None:
        if not self.fleet_results:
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
            for alias, res in self.fleet_results.items()
        ]
        Path(dest).write_text("\n\n".join(blocks) + "\n", encoding="utf-8")
        self._set_banner(f"Exported fleet output to {Path(dest).name}.", BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)

    def _on_scan_health(self) -> None:
        if self.is_running:
            return
        targets = self._selected_servers() or self._filtered_enabled_targets()
        if not targets:
            messagebox.showinfo("No Servers", "Add/enable servers or select rows to scan.", parent=self.root)
            return
        try:
            workers = max(1, min(int(self.var_parallel.get() or "3"), len(targets)))
        except ValueError:
            workers = 1

        self.health_snapshots.clear()
        for item_id in self.health_tree.get_children():
            self.health_tree.delete(item_id)
        for srv in targets:
            self.health_tree.insert(
                "",
                tk.END,
                iid=srv.alias,
                values=(srv.alias, "Scanning...", "-", "-", "-", "-", "-", "-", "-"),
                tags=("running",),
            )

        self.cancel_event.clear()
        self.is_running = True
        self._refresh_buttons()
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

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()

    def _handle_health_item_done(self, snap: ServerHealthSnapshot) -> None:
        self.health_snapshots.append(snap)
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
        if self.health_tree.exists(snap.alias):
            self.health_tree.item(snap.alias, values=values, tags=(tag,))

    def _handle_health_all_done(self, snaps: list[ServerHealthSnapshot], total: int) -> None:
        self.is_running = False
        online = sum(1 for s in snaps if s.success)
        alerts = sum(1 for s in snaps if not s.success or s.disk_used_pct >= 85 or s.mem_used_pct >= 90)
        summary = f"Health scan complete: {online}/{total} online | {alerts} warning/offline"
        if alerts > 0:
            self._set_banner(summary, BG_WARNING, FG_WARNING, ACCENT_WARNING)
        else:
            self._set_banner(summary, BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)
        self._refresh_buttons()

    def _on_export_health_csv(self) -> None:
        if not self.health_snapshots:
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
                ["alias", "success", "os_name", "kernel", "uptime", "disk_used_pct", "disk_free", "mem_used_pct", "mem_summary", "load_avg", "checked_at", "error_message"]
            )
            for s in self.health_snapshots:
                writer.writerow(
                    [s.alias, int(s.success), s.os_name, s.kernel, s.uptime, s.disk_used_pct, s.disk_free, s.mem_used_pct, s.mem_summary, s.load_avg, s.checked_at, s.error_message]
                )
        self._set_banner(f"Exported health inventory to {Path(dest).name}.", BG_SUCCESS, FG_SUCCESS, ACCENT_SUCCESS)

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
                elif kind == "test_done":
                    self._handle_test_done(item[1], item[2], item[3], item[4])
                elif kind == "reboot_done":
                    self._handle_reboot_done(item[1], item[2], item[3], item[4])
                elif kind == "rolling_reboot_item_done":
                    self._handle_rolling_reboot_item_done(item[1], item[2], item[3], item[4])
                elif kind == "rolling_reboot_all_done":
                    self._handle_rolling_reboot_all_done(item[1], item[2])
                elif kind == "fleet_item_done":
                    self._handle_fleet_item_done(item[1])
                elif kind == "fleet_all_done":
                    self._handle_fleet_all_done(item[1], item[2])
                elif kind == "health_item_done":
                    self._handle_health_item_done(item[1])
                elif kind == "health_all_done":
                    self._handle_health_all_done(item[1], item[2])
                elif kind == "update_available":
                    info: ReleaseInfo = item[1]
                    self.available_release = info
                    self.lbl_update_badge.configure(text=f"Update {info.tag}")
                    self.lbl_update_badge.bind("<Button-1>", lambda _e: self._on_update_badge_click())
                    self.lbl_update_badge.pack(side="left", padx=(6, 0))
                elif kind == "self_update_progress":
                    done_b, total_b = item[1], item[2]
                    if total_b > 0:
                        pct = min(100, int(done_b * 100 / total_b))
                        self.lbl_update_badge.configure(text=f"Updating {pct}%")
                elif kind == "self_update_done":
                    verified_path: Path = item[1]
                    self.is_downloading_update = False
                    if self.available_release:
                        self.lbl_update_badge.configure(text=f"Update {self.available_release.tag}")
                    if sys.platform == "win32":
                        self._set_banner(
                            f"Verified SHA-256! Launching {verified_path.name}...",
                            BG_SUCCESS,
                            FG_SUCCESS,
                            ACCENT_SUCCESS,
                        )
                        try:
                            launch_windows_installer(verified_path)
                            self._on_close()
                            return
                        except Exception as exc:
                            messagebox.showerror("Installer Launch Failed", str(exc), parent=self.root)
                    else:
                        self._set_banner(
                            f"Verified update saved: {verified_path}",
                            BG_SUCCESS,
                            FG_SUCCESS,
                            ACCENT_SUCCESS,
                        )
                        messagebox.showinfo(
                            "Verified Update Ready",
                            f"Downloaded and verified SHA-256:\n{verified_path}",
                            parent=self.root,
                        )
                elif kind == "self_update_error":
                    self.is_downloading_update = False
                    if self.available_release:
                        self.lbl_update_badge.configure(text=f"Update {self.available_release.tag}")
                    err_msg = item[1]
                    self._set_banner(f"Update verification failed: {err_msg}", BG_ERROR, FG_ERROR, ACCENT_ERROR)
                    messagebox.showerror("Update Failed", err_msg, parent=self.root)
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
    auto_start: bool = False,
    env_path: Path | None = None,
    db_path: Path | None = None,
    check_updates: bool = False,
) -> tk.Tk:
    """Create and configure the Tkinter root window."""
    enable_dpi_awareness()
    root = tk.Tk()
    resolved_env = ENV_PATH if env_path is None else env_path
    resolved_db = DB_PATH if db_path is None else db_path
    root._app = SshUpdaterApp(
        root,
        auto_start=auto_start,
        env_path=resolved_env,
        db_path=resolved_db,
        check_updates=check_updates,
    )
    return root


if __name__ == "__main__":
    if "--headless" in sys.argv[1:]:
        raise SystemExit(run_cli(sys.argv[1:]))
    app_root = create_app(auto_start=False, check_updates=True)
    app_root.mainloop()
