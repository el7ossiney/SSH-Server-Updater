"""Modern desktop GUI application shell composing views and controllers."""

from pathlib import Path
import queue
import sys
import threading
import tkinter as tk
from tkinter import ttk

from ssh_updater import APP_VERSION, resolve_app_dir, resolve_data_dir, resource_path
from ssh_updater.application.cli import run_cli
from ssh_updater.domain.ssh_config import load_ssh_runtime_settings
from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner
from ssh_updater.infrastructure.terminal_launcher import open_ssh_terminal
from ssh_updater.ui.batch_controller import BatchController
from ssh_updater.ui.dialogs import (
    DockerDialog,
    FileTransferDialog,
    ScheduleDialog,
    ServicesDialog,
    SettingsDialog,
)
from ssh_updater.ui.theme import (
    ACCENT_INFO,
    BG_CANVAS,
    BG_INFO,
    BG_RAIL,
    BG_SUCCESS,
    BG_SURFACE,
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
    FONT_SMALL,
    FONT_SMALL_BOLD,
    FONT_TITLE,
    FONT_UI_BOLD,
    NAV_ACTIVE,
    apply_dark_titlebar,
    configure_ttk_styles,
    enable_dpi_awareness,
    make_button,
    make_card,
)
from ssh_updater.ui.update_controller import UpdateController
from ssh_updater.ui.views.dashboard_view import DashboardView
from ssh_updater.ui.views.fleet_view import FleetView, _format_fleet_preview
from ssh_updater.ui.views.health_view import HealthView
from ssh_updater.ui.views.history_view import HistoryView

APP_DIR = resolve_app_dir()
DATA_DIR = resolve_data_dir()
ENV_PATH = DATA_DIR / ".env"
DB_PATH = DATA_DIR / "updater.db"


class SshUpdaterApp:
    """Thin shell composing sidebar navigation, KPIs, views, and background controllers."""

    def __init__(
        self,
        root: tk.Tk,
        auto_start: bool = False,
        env_path: Path | None = None,
        db_path: Path | None = None,
        check_updates: bool = False,
    ) -> None:
        self.root = root
        self.env_path = ENV_PATH if env_path is None else env_path
        self.db_path = DB_PATH if db_path is None else db_path
        self.db = DatabaseStore(self.db_path)
        self.runner = SshAliasRunner()
        self.runner.configure(load_ssh_runtime_settings(self.db))
        self.ui_queue: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.is_running = False
        self.active_view = "dashboard"
        self._after_id: str | None = None
        self.var_parallel = tk.StringVar(value="3")
        self.var_canary = tk.BooleanVar(value=False)
        self.var_stop_on_error = tk.BooleanVar(value=False)

        self.kpi_vars = {
            "total": tk.StringVar(value="0"),
            "uptodate": tk.StringVar(value="0"),
            "reboot": tk.StringVar(value="0"),
            "failed": tk.StringVar(value="0"),
        }

        self._configure_window()
        self._build_layout(check_updates=check_updates)

        imported = self.db.import_from_env_if_empty(self.env_path)
        self.dashboard_view.reload_servers_table()
        self.history_view.refresh()

        if imported > 0:
            self.dashboard_view.append_log(
                f"[INIT] Imported {imported} server(s) from .env into SQLite ({self.db_path.name}).\n",
                "info",
            )

        self._switch_view("dashboard")
        self._poll_queue()

        if check_updates:
            self.update_ctrl.start()
        if auto_start and any(s.enabled for s in self.dashboard_view.servers):
            self.root.after(250, self.batch_ctrl.run_all)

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

    def _build_layout(self, check_updates: bool) -> None:
        shell = tk.Frame(self.root, bg=BG_CANVAS)
        shell.pack(fill="both", expand=True)
        shell.grid_columnconfigure(0, weight=0, minsize=196)
        shell.grid_columnconfigure(1, weight=1)
        shell.grid_rowconfigure(0, weight=1)

        self._build_sidebar(shell)
        self.update_ctrl = UpdateController(
            root=self.root,
            ui_queue=self.ui_queue,
            lbl_update_badge=self.lbl_update_badge,
            set_banner=self._set_banner,
            on_close_app=self._on_close,
            check_updates=check_updates,
            app_version=APP_VERSION,
        )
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

        brand = tk.Frame(rail, bg=BG_RAIL)
        brand.grid(row=0, column=0, sticky="ew", pady=(0, 20))

        tk.Label(
            brand, text="SSH Updater", bg=BG_RAIL, fg=FG_PRIMARY, font=FONT_TITLE, anchor="w"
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

        tk.Label(
            rail, text="WORKSPACE", bg=BG_RAIL, fg=FG_MUTED, font=FONT_SMALL_BOLD, anchor="w"
        ).grid(row=1, column=0, sticky="ew", pady=(0, 6))

        self.btn_nav_dash = make_button(
            rail, "  Dashboard", lambda: self._switch_view("dashboard"), variant="nav", padx=12, pady=9
        )
        self.btn_nav_dash.configure(anchor="w")
        self.btn_nav_dash.grid(row=2, column=0, sticky="ew", pady=(0, 4))

        self.btn_nav_fleet = make_button(
            rail, "  Fleet Console", lambda: self._switch_view("fleet"), variant="nav", padx=12, pady=9
        )
        self.btn_nav_fleet.configure(anchor="w")
        self.btn_nav_fleet.grid(row=3, column=0, sticky="ew", pady=(0, 4))

        self.btn_nav_health = make_button(
            rail, "  Health & Inventory", lambda: self._switch_view("health"), variant="nav", padx=12, pady=9
        )
        self.btn_nav_health.configure(anchor="w")
        self.btn_nav_health.grid(row=4, column=0, sticky="ew", pady=(0, 4))

        self.btn_nav_hist = make_button(
            rail, "  Logs History", lambda: self._switch_view("history"), variant="nav", padx=12, pady=9
        )
        self.btn_nav_hist.configure(anchor="w")
        self.btn_nav_hist.grid(row=5, column=0, sticky="ew", pady=(0, 4))

        self.btn_nav_sched = make_button(
            rail, "  Schedule", self._on_open_schedule, variant="nav", padx=12, pady=9
        )
        self.btn_nav_sched.configure(anchor="w")
        self.btn_nav_sched.grid(row=6, column=0, sticky="ew", pady=(0, 4))

        self.btn_nav_settings = make_button(
            rail, "  Settings", self._on_open_settings, variant="nav", padx=12, pady=9
        )
        self.btn_nav_settings.configure(anchor="w")
        self.btn_nav_settings.grid(row=7, column=0, sticky="ew", pady=(0, 4))

        footer = tk.Frame(
            rail, bg=BG_SURFACE, padx=12, pady=12, highlightthickness=1, highlightbackground=BORDER
        )
        footer.grid(row=9, column=0, sticky="ew")
        footer.grid_columnconfigure(0, weight=1)

        tk.Label(
            footer, text="Parallel Workers", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL_BOLD, anchor="w"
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
            footer, text=f"DB: {self.db_path.name}", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_MONO, anchor="w"
        ).grid(row=4, column=0, sticky="ew")

    def _build_main_area(self, parent: tk.Widget) -> None:
        main = tk.Frame(parent, bg=BG_CANVAS, padx=16, pady=16)
        main.grid(row=0, column=1, sticky="nsew")
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(3, weight=1)

        # Row 0: Prominent in-app live update bar (hidden until update arrives)
        self.update_ctrl.build_bar(main)

        # Row 1: KPI Cards
        kpi_row = tk.Frame(main, bg=BG_CANVAS)
        kpi_row.grid(row=1, column=0, sticky="ew", pady=(0, 10))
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
                card, textvariable=self.kpi_vars[key], bg=BG_SURFACE, fg=color, font=FONT_KPI, anchor="w"
            ).pack(anchor="w", pady=(2, 0))

        # Row 2: Status Banner
        self.banner_card = tk.Frame(
            main, bg=BG_SURFACE, highlightthickness=1, highlightbackground=BORDER
        )
        self.banner_card.grid(row=2, column=0, sticky="ew", pady=(0, 12))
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

        # Row 3: View Host
        self.view_host = tk.Frame(main, bg=BG_CANVAS)
        self.view_host.grid(row=3, column=0, sticky="nsew")
        self.view_host.grid_rowconfigure(0, weight=1)
        self.view_host.grid_columnconfigure(0, weight=1)

        self.view_dashboard = tk.Frame(self.view_host, bg=BG_CANVAS)
        self.view_dashboard.grid(row=0, column=0, sticky="nsew")

        self.view_fleet = tk.Frame(self.view_host, bg=BG_CANVAS)
        self.view_fleet.grid(row=0, column=0, sticky="nsew")

        self.view_health = tk.Frame(self.view_host, bg=BG_CANVAS)
        self.view_health.grid(row=0, column=0, sticky="nsew")

        self.view_history = tk.Frame(self.view_host, bg=BG_CANVAS)
        self.view_history.grid(row=0, column=0, sticky="nsew")

        server_actions = {
            "open_terminal": self._open_ssh_terminal,
            "inspect_services": self._open_services_dialog,
            "inspect_docker": self._open_docker_dialog,
            "file_transfer": self._open_file_transfer_dialog,
            "copy_alias": self._copy_alias,
        }
        self.dashboard_view = DashboardView(
            parent=self.view_dashboard,
            root=self.root,
            db=self.db,
            is_running=lambda: self.is_running,
            on_selection_changed=self._refresh_buttons,
            set_banner=self._set_banner,
            update_kpis=self._update_kpis,
            batch_actions={
                "run_all": lambda: self.batch_ctrl.run_all(),
                "check_only": lambda: self.batch_ctrl.check_only(),
                "run_selected": lambda: self.batch_ctrl.run_selected(),
                "test_conn": lambda: self.batch_ctrl.test_connection(),
                "stop": lambda: self.batch_ctrl.stop(),
                "reboot_selected": lambda: self.batch_ctrl.reboot_selected(),
                "rolling_reboot": lambda: self.batch_ctrl.rolling_reboot(),
            },
            server_actions=server_actions,
        )
        self.history_view = HistoryView(
            parent=self.view_history,
            root=self.root,
            db=self.db,
            set_banner=self._set_banner,
        )
        self.batch_ctrl = BatchController(
            root=self.root,
            db=self.db,
            runner=self.runner,
            ui_queue=self.ui_queue,
            cancel_event=self.cancel_event,
            var_parallel=self.var_parallel,
            var_canary=self.var_canary,
            var_stop_on_error=self.var_stop_on_error,
            dashboard_view=self.dashboard_view,
            history_view=self.history_view,
            switch_view=self._switch_view,
            is_running=lambda: self.is_running,
            set_running=self._set_running,
            set_banner=self._set_banner,
            update_kpis=self._update_kpis,
        )
        self.fleet_view = FleetView(
            parent=self.view_fleet,
            root=self.root,
            db=self.db,
            runner=self.runner,
            ui_queue=self.ui_queue,
            cancel_event=self.cancel_event,
            var_parallel=self.var_parallel,
            get_selected_servers=self.dashboard_view.selected_servers,
            get_enabled_targets=self.dashboard_view.filtered_enabled_targets,
            is_running=lambda: self.is_running,
            set_running=self._set_running,
            set_banner=self._set_banner,
            server_actions=server_actions,
        )
        self.health_view = HealthView(
            parent=self.view_health,
            root=self.root,
            runner=self.runner,
            ui_queue=self.ui_queue,
            cancel_event=self.cancel_event,
            var_parallel=self.var_parallel,
            get_selected_servers=self.dashboard_view.selected_servers,
            get_enabled_targets=self.dashboard_view.filtered_enabled_targets,
            is_running=lambda: self.is_running,
            set_running=self._set_running,
            set_banner=self._set_banner,
            server_actions=server_actions,
            db=self.db,
        )

    def _open_ssh_terminal(self, alias: str) -> None:
        ok, msg = open_ssh_terminal(alias)
        if ok:
            self._set_banner(msg, BG_INFO, FG_INFO, ACCENT_INFO)
        else:
            self._set_banner(msg, BG_WARNING, FG_WARNING, ACCENT_INFO)

    def _open_services_dialog(self, alias: str) -> None:
        target = next((s for s in self.db.list_servers(only_enabled=False) if s.alias == alias), None)
        if target is None:
            self._set_banner(f"Server '{alias}' not found in database.", BG_WARNING, FG_WARNING, ACCENT_INFO)
            return
        dlg = ServicesDialog(self.root, target, self.runner)
        self.root.wait_window(dlg)

    def _open_docker_dialog(self, alias: str) -> None:
        target = next((s for s in self.db.list_servers(only_enabled=False) if s.alias == alias), None)
        if target is None:
            self._set_banner(f"Server '{alias}' not found in database.", BG_WARNING, FG_WARNING, ACCENT_INFO)
            return
        dlg = DockerDialog(self.root, target, self.runner)
        self.root.wait_window(dlg)

    def _open_file_transfer_dialog(self, alias: str) -> None:
        selected = self.dashboard_view.selected_servers() if self.active_view == "dashboard" else []
        targets = selected if any(s.alias == alias for s in selected) and len(selected) > 1 else []
        if not targets:
            target = next((s for s in self.db.list_servers(only_enabled=False) if s.alias == alias), None)
            if target is None:
                self._set_banner(f"Server '{alias}' not found in database.", BG_WARNING, FG_WARNING, ACCENT_INFO)
                return
            targets = [target]
        dlg = FileTransferDialog(self.root, targets, connect_timeout=self.runner.connect_timeout)
        self.root.wait_window(dlg)

    def _copy_alias(self, alias: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(alias)
        self._set_banner(f"Copied alias '{alias}' to clipboard.", BG_SURFACE, FG_INFO, ACCENT_INFO)

    def _set_running(self, running: bool) -> None:
        self.is_running = running
        self._refresh_buttons()

    def _refresh_buttons(self) -> None:
        self.combo_parallel.configure(state="disabled" if self.is_running else "readonly")
        self.dashboard_view.refresh_buttons(self.is_running, self.batch_ctrl.run_results)
        self.fleet_view.refresh_buttons(self.is_running)
        self.health_view.refresh_buttons(self.is_running)

    def _switch_view(self, view_name: str) -> None:
        self.active_view = view_name
        nav_buttons = {
            "dashboard": (self.view_dashboard, self.btn_nav_dash),
            "fleet": (self.view_fleet, self.btn_nav_fleet),
            "health": (self.view_health, self.btn_nav_health),
            "history": (self.view_history, self.btn_nav_hist),
        }
        if view_name == "history":
            self.history_view.refresh()
        elif view_name == "fleet":
            self.fleet_view.reload_snippets()

        for key, (frame, btn) in nav_buttons.items():
            if key == view_name:
                frame.tkraise()
                btn.configure(bg=NAV_ACTIVE, fg=FG_PRIMARY)
                btn._base_bg = NAV_ACTIVE  # type: ignore[attr-defined]
            else:
                btn.configure(bg=BG_RAIL, fg=FG_SECONDARY)
                btn._base_bg = BG_RAIL  # type: ignore[attr-defined]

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

    def _on_open_schedule(self) -> None:
        dlg = ScheduleDialog(self.root, self.db, self.db.list_groups())
        self.root.wait_window(dlg)

    def _on_open_settings(self) -> None:
        dlg = SettingsDialog(self.root, self.db)
        self.root.wait_window(dlg)
        if getattr(dlg, "saved", False):
            self.runner.configure(load_ssh_runtime_settings(self.db))
            self.health_view.refresh_thresholds_label()
        if getattr(dlg, "profile_imported", False):
            self.dashboard_view.reload_servers_table()

    def _poll_queue(self) -> None:
        handlers = {
            "log": lambda item: self.dashboard_view.append_log(item[1], item[2]),
            "server_stage": lambda item: self.batch_ctrl.handle_server_stage(item[1], item[2], item[3], item[4]),
            "server_done": lambda item: self.batch_ctrl.handle_server_done(item[1], item[2]),
            "all_done": lambda item: self.batch_ctrl.handle_all_done(item[1], item[2], item[3]),
            "test_done": lambda item: self.batch_ctrl.handle_test_done(item[1], item[2], item[3], item[4]),
            "reboot_done": lambda item: self.batch_ctrl.handle_reboot_done(item[1], item[2], item[3], item[4]),
            "rolling_reboot_item_done": lambda item: self.batch_ctrl.handle_rolling_reboot_item_done(
                item[1], item[2], item[3], item[4]
            ),
            "rolling_reboot_all_done": lambda item: self.batch_ctrl.handle_rolling_reboot_all_done(item[1], item[2]),
            "fleet_item_done": lambda item: self.fleet_view.handle_item_done(item[1]),
            "fleet_all_done": lambda item: self.fleet_view.handle_all_done(item[1], item[2]),
            "health_item_done": lambda item: self.health_view.handle_item_done(item[1]),
            "health_all_done": lambda item: self.health_view.handle_all_done(item[1], item[2]),
            "update_available": lambda item: self.update_ctrl.handle_update_available(item[1]),
            "self_update_progress": lambda item: self.update_ctrl.handle_progress(item[1], item[2]),
            "self_update_error": lambda item: self.update_ctrl.handle_error(item[1]),
        }
        try:
            while True:
                item = self.ui_queue.get_nowait()
                kind = item[0]
                if kind == "self_update_done":
                    if self.update_ctrl.handle_done(item[1]):
                        return
                elif kind in handlers:
                    handlers[kind](item)
        except queue.Empty:
            pass
        self._after_id = self.root.after(50, self._poll_queue)

    def _on_close(self) -> None:
        self.cancel_event.set()
        self.runner.terminate_active()
        self.update_ctrl.stop()
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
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
