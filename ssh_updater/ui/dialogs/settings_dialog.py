"""Modal tabbed dialog for notifications (webhooks/SMTP), SSH/health settings, maintenance, and backups."""

from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from ssh_updater.domain.health import (
    HealthThresholds,
    load_health_thresholds,
    save_health_thresholds,
)
from ssh_updater.domain.maintenance import (
    WEEKDAYS,
    MaintenanceWindow,
    load_maintenance_window,
    save_maintenance_window,
)
from ssh_updater.domain.ssh_config import (
    SshRuntimeSettings,
    load_ssh_runtime_settings,
    save_ssh_runtime_settings,
)
from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.infrastructure.notifier import (
    WEBHOOK_TYPES,
    NotificationConfig,
    load_notification_config,
    save_notification_config,
    send_desktop_notification,
    send_webhook,
)
from ssh_updater.infrastructure.profile_io import export_profile, import_profile
from ssh_updater.ui.dialogs.common import center_dialog
from ssh_updater.ui.theme import (
    BG_CANVAS,
    BG_SURFACE,
    BORDER,
    FG_MUTED,
    FG_PRIMARY,
    FONT_SECTION,
    FONT_SMALL,
    FONT_UI,
    apply_dark_titlebar,
    make_button,
    make_entry,
)


class SettingsDialog(tk.Toplevel):
    """Modal tabbed dialog for notifications, SSH/health settings, maintenance, and backups."""

    def __init__(self, parent: tk.Tk, db: DatabaseStore) -> None:
        super().__init__(parent)
        self.db = db
        self.saved = False
        self.profile_imported = False

        cfg = load_notification_config(db)
        self.var_desktop = tk.BooleanVar(value=cfg.desktop_enabled)
        self.var_webhook_type = tk.StringVar(value=cfg.webhook_type)
        self.var_webhook_url = tk.StringVar(value=cfg.webhook_url)
        self.var_show_url = tk.BooleanVar(value=False)
        self.var_chat_id = tk.StringVar(value=cfg.telegram_chat_id)
        self.var_only_alert = tk.BooleanVar(value=cfg.only_on_alert)

        self.var_smtp_host = tk.StringVar(value=cfg.smtp_host)
        self.var_smtp_port = tk.StringVar(value=str(cfg.smtp_port))
        self.var_smtp_user = tk.StringVar(value=cfg.smtp_user)
        self.var_smtp_pw = tk.StringVar(value=cfg.smtp_password)
        self.var_smtp_from = tk.StringVar(value=cfg.smtp_from)
        self.var_smtp_to = tk.StringVar(value=cfg.smtp_to)
        self.var_smtp_tls = tk.BooleanVar(value=cfg.smtp_use_tls)

        maint = load_maintenance_window(db)
        self.var_maint_enabled = tk.BooleanVar(value=maint.enabled)
        self.var_maint_start = tk.StringVar(value=maint.start_hhmm)
        self.var_maint_end = tk.StringVar(value=maint.end_hhmm)
        self.var_maint_days: dict[str, tk.BooleanVar] = {
            day: tk.BooleanVar(value=(day in maint.days)) for day in WEEKDAYS
        }

        ssh_cfg = load_ssh_runtime_settings(db)
        self.var_ssh_timeout = tk.StringVar(value=str(ssh_cfg.connect_timeout))
        self.var_ssh_retries = tk.StringVar(value=str(ssh_cfg.max_retries))

        ht = load_health_thresholds(db)
        self.var_disk_warn = tk.StringVar(value=str(ht.disk_warn_pct))
        self.var_disk_crit = tk.StringVar(value=str(ht.disk_crit_pct))
        self.var_mem_warn = tk.StringVar(value=str(ht.mem_warn_pct))
        self.var_mem_crit = tk.StringVar(value=str(ht.mem_crit_pct))
        self.var_ssl_warn = tk.StringVar(value=str(ht.ssl_warn_days))
        self.var_ssl_crit = tk.StringVar(value=str(ht.ssl_crit_days))
        self.var_cooldown = tk.StringVar(value=str(ht.alert_cooldown_min))

        self.title("Settings")
        self.configure(bg=BG_SURFACE)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self._build_dialog()
        self._sync_fields()
        apply_dark_titlebar(self)
        self.bind("<Escape>", lambda _e: self.destroy())
        center_dialog(self, parent)

    def _build_dialog(self) -> None:
        outer = tk.Frame(self, bg=BG_SURFACE, padx=18, pady=14)
        outer.pack(fill="both", expand=True)
        outer.grid_columnconfigure(0, weight=1)
        outer.grid_rowconfigure(0, weight=1)

        notebook = ttk.Notebook(outer, style="Modern.TNotebook")
        notebook.grid(row=0, column=0, sticky="nsew")

        tab_notif = tk.Frame(notebook, bg=BG_SURFACE, padx=16, pady=14)
        tab_ssh = tk.Frame(notebook, bg=BG_SURFACE, padx=16, pady=14)
        tab_maint = tk.Frame(notebook, bg=BG_SURFACE, padx=16, pady=14)

        notebook.add(tab_notif, text="Notifications")
        notebook.add(tab_ssh, text="SSH & Health")
        notebook.add(tab_maint, text="Maintenance & Backup")

        self._build_notifications_tab(tab_notif)
        self._build_ssh_health_tab(tab_ssh)
        self._build_maint_backup_tab(tab_maint)

        tk.Frame(outer, bg=BORDER, height=1).grid(row=1, column=0, sticky="ew", pady=(12, 10))
        btn_bar = tk.Frame(outer, bg=BG_SURFACE)
        btn_bar.grid(row=2, column=0, sticky="ew")
        make_button(btn_bar, "Save", self._on_save, variant="primary", padx=16, pady=6).pack(side="right")
        make_button(btn_bar, "Cancel", self.destroy, variant="secondary", padx=14, pady=6).pack(
            side="right", padx=(0, 8)
        )

    def _build_notifications_tab(self, parent: tk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_columnconfigure(1, weight=1)

        tk.Checkbutton(
            parent,
            text="Show OS desktop notification when batch finishes",
            variable=self.var_desktop,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))

        tk.Checkbutton(
            parent,
            text="Notify only on failures or alert thresholds",
            variable=self.var_only_alert,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 10))

        tk.Label(parent, text="Alert Provider", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL, anchor="w").grid(
            row=2, column=0, sticky="ew", padx=(0, 10), pady=(0, 4)
        )
        tk.Label(parent, text="Telegram Chat ID", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL, anchor="w").grid(
            row=2, column=1, sticky="ew", pady=(0, 4)
        )
        self.combo_type = ttk.Combobox(
            parent,
            textvariable=self.var_webhook_type,
            values=list(WEBHOOK_TYPES),
            state="readonly",
            style="Modern.TCombobox",
            width=26,
        )
        self.combo_type.grid(row=3, column=0, sticky="ew", padx=(0, 10), pady=(0, 10))
        self.combo_type.bind("<<ComboboxSelected>>", lambda _e: self._sync_fields())

        self.entry_chat = make_entry(parent, self.var_chat_id, width=26)
        self.entry_chat.grid(row=3, column=1, sticky="ew", ipady=4, pady=(0, 10))

        self.lbl_url = tk.Label(
            parent,
            text="Webhook URL (Discord/Slack/Custom) or Telegram Bot Token",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
            anchor="w",
        )
        self.lbl_url.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 4))

        url_row = tk.Frame(parent, bg=BG_SURFACE)
        url_row.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(0, 12))
        url_row.grid_columnconfigure(0, weight=1)
        self.entry_url = make_entry(url_row, self.var_webhook_url, show="•", width=44)
        self.entry_url.grid(row=0, column=0, sticky="ew", ipady=4, padx=(0, 8))
        self.chk_show_url = tk.Checkbutton(
            url_row,
            text="Show",
            variable=self.var_show_url,
            command=lambda: self.entry_url.configure(show="" if self.var_show_url.get() else "•"),
            bg=BG_SURFACE,
            fg=FG_MUTED,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        )
        self.chk_show_url.grid(row=0, column=1, sticky="w")

        tk.Frame(parent, bg=BORDER, height=1).grid(row=6, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        tk.Label(
            parent,
            text="Email SMTP Settings (when provider = smtp)",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SMALL,
            anchor="w",
        ).grid(row=7, column=0, columnspan=2, sticky="ew", pady=(0, 6))

        smtp_grid = tk.Frame(parent, bg=BG_SURFACE)
        smtp_grid.grid(row=8, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        smtp_grid.grid_columnconfigure(0, weight=1)
        smtp_grid.grid_columnconfigure(1, weight=1)

        tk.Label(smtp_grid, text="SMTP Host", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=0, column=0, sticky="w", padx=(0, 10)
        )
        tk.Label(smtp_grid, text="Port (587=STARTTLS, 465=SSL)", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=0, column=1, sticky="w"
        )
        self.entry_smtp_host = make_entry(smtp_grid, self.var_smtp_host, width=26)
        self.entry_smtp_host.grid(row=1, column=0, sticky="ew", ipady=3, padx=(0, 10), pady=(2, 6))
        self.entry_smtp_port = make_entry(smtp_grid, self.var_smtp_port, width=12)
        self.entry_smtp_port.grid(row=1, column=1, sticky="ew", ipady=3, pady=(2, 6))

        tk.Label(smtp_grid, text="SMTP Username", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=2, column=0, sticky="w", padx=(0, 10)
        )
        tk.Label(smtp_grid, text="SMTP Password", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=2, column=1, sticky="w"
        )
        self.entry_smtp_user = make_entry(smtp_grid, self.var_smtp_user, width=26)
        self.entry_smtp_user.grid(row=3, column=0, sticky="ew", ipady=3, padx=(0, 10), pady=(2, 6))
        self.entry_smtp_pw = make_entry(smtp_grid, self.var_smtp_pw, show="•", width=22)
        self.entry_smtp_pw.grid(row=3, column=1, sticky="ew", ipady=3, pady=(2, 6))

        tk.Label(smtp_grid, text="From Email", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=4, column=0, sticky="w", padx=(0, 10)
        )
        tk.Label(smtp_grid, text="To Email(s, comma-separated)", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=4, column=1, sticky="w"
        )
        self.entry_smtp_from = make_entry(smtp_grid, self.var_smtp_from, width=26)
        self.entry_smtp_from.grid(row=5, column=0, sticky="ew", ipady=3, padx=(0, 10), pady=(2, 6))
        self.entry_smtp_to = make_entry(smtp_grid, self.var_smtp_to, width=26)
        self.entry_smtp_to.grid(row=5, column=1, sticky="ew", ipady=3, pady=(2, 6))

        self.chk_smtp_tls = tk.Checkbutton(
            parent,
            text="Use STARTTLS",
            variable=self.var_smtp_tls,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_SMALL,
        )
        self.chk_smtp_tls.grid(row=9, column=0, sticky="w")

        make_button(parent, "Send Test Alert", self._on_test, variant="secondary", padx=12, pady=5).grid(
            row=9, column=1, sticky="e"
        )

    def _build_ssh_health_tab(self, parent: tk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_columnconfigure(1, weight=1)

        tk.Label(
            parent, text="SSH Connection", bg=BG_SURFACE, fg=FG_PRIMARY, font=FONT_SECTION, anchor="w"
        ).grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))

        tk.Label(parent, text="Connect Timeout (5-60s)", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=1, column=0, sticky="w", padx=(0, 12), pady=(0, 4)
        )
        tk.Label(parent, text="Transient Retries (0-2)", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=1, column=1, sticky="w", pady=(0, 4)
        )
        self.entry_ssh_timeout = make_entry(parent, self.var_ssh_timeout, width=16)
        self.entry_ssh_timeout.grid(row=2, column=0, sticky="ew", ipady=4, padx=(0, 12), pady=(0, 14))
        self.combo_ssh_retries = ttk.Combobox(
            parent,
            textvariable=self.var_ssh_retries,
            values=("0", "1", "2"),
            state="readonly",
            style="Modern.TCombobox",
            width=14,
        )
        self.combo_ssh_retries.grid(row=2, column=1, sticky="ew", pady=(0, 14))

        tk.Frame(parent, bg=BORDER, height=1).grid(row=3, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        tk.Label(
            parent, text="Health Alert Thresholds & Cooldown", bg=BG_SURFACE, fg=FG_PRIMARY, font=FONT_SECTION, anchor="w"
        ).grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 8))

        fields = [
            ("Disk Warning %", self.var_disk_warn, "Disk Critical %", self.var_disk_crit),
            ("RAM Warning %", self.var_mem_warn, "RAM Critical %", self.var_mem_crit),
            ("SSL Warning (days)", self.var_ssl_warn, "SSL Critical (days)", self.var_ssl_crit),
        ]
        row_idx = 5
        for l1, v1, l2, v2 in fields:
            tk.Label(parent, text=l1, bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
                row=row_idx, column=0, sticky="w", padx=(0, 12)
            )
            tk.Label(parent, text=l2, bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
                row=row_idx, column=1, sticky="w"
            )
            make_entry(parent, v1, width=16).grid(row=row_idx + 1, column=0, sticky="ew", ipady=4, padx=(0, 12), pady=(2, 8))
            make_entry(parent, v2, width=16).grid(row=row_idx + 1, column=1, sticky="ew", ipady=4, pady=(2, 8))
            row_idx += 2

        tk.Label(
            parent,
            text="Alert Deduplication Cooldown (minutes, 0 = always notify)",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
        ).grid(row=row_idx, column=0, columnspan=2, sticky="w", pady=(2, 4))
        make_entry(parent, self.var_cooldown, width=18).grid(row=row_idx + 1, column=0, sticky="ew", ipady=4)

    def _build_maint_backup_tab(self, parent: tk.Frame) -> None:
        parent.grid_columnconfigure(0, weight=1)

        tk.Label(
            parent,
            text="Maintenance Window (Auto/Headless Safety)",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", pady=(0, 8))

        tk.Checkbutton(
            parent,
            text="Only allow automatic updates inside maintenance window",
            variable=self.var_maint_enabled,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=1, column=0, sticky="w", pady=(0, 10))

        times_row = tk.Frame(parent, bg=BG_SURFACE)
        times_row.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        tk.Label(times_row, text="Start (HH:MM):", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        make_entry(times_row, self.var_maint_start, width=8).pack(side="left", ipady=3, padx=(0, 16))
        tk.Label(times_row, text="End (HH:MM):", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        make_entry(times_row, self.var_maint_end, width=8).pack(side="left", ipady=3)

        days_row = tk.Frame(parent, bg=BG_SURFACE)
        days_row.grid(row=3, column=0, sticky="w", pady=(0, 16))
        for day in WEEKDAYS:
            tk.Checkbutton(
                days_row,
                text=day,
                variable=self.var_maint_days[day],
                bg=BG_SURFACE,
                fg=FG_PRIMARY,
                selectcolor=BG_CANVAS,
                activebackground=BG_SURFACE,
                activeforeground=FG_PRIMARY,
                font=FONT_SMALL,
            ).pack(side="left", padx=(0, 6))

        tk.Frame(parent, bg=BORDER, height=1).grid(row=4, column=0, sticky="ew", pady=(0, 12))
        tk.Label(
            parent,
            text="Profile Backup & Restore (No Passwords)",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=5, column=0, sticky="ew", pady=(0, 10))

        backup_bar = tk.Frame(parent, bg=BG_SURFACE)
        backup_bar.grid(row=6, column=0, sticky="ew")
        make_button(
            backup_bar,
            "Export Profile (JSON)",
            self._on_export_profile,
            variant="secondary",
            padx=12,
            pady=6,
        ).pack(side="left", padx=(0, 8))
        make_button(
            backup_bar,
            "Import Profile (JSON)",
            self._on_import_profile,
            variant="secondary",
            padx=12,
            pady=6,
        ).pack(side="left")

    def _sync_fields(self) -> None:
        wtype = self.var_webhook_type.get().strip().lower()
        url_state = "normal" if wtype in ("discord", "slack", "telegram", "custom_webhook") else "disabled"
        chat_state = "normal" if wtype == "telegram" else "disabled"
        smtp_state = "normal" if wtype == "smtp" else "disabled"

        self.entry_url.configure(state=url_state)
        self.chk_show_url.configure(state=url_state)
        self.entry_chat.configure(state=chat_state)
        for widget in (
            self.entry_smtp_host,
            self.entry_smtp_port,
            self.entry_smtp_user,
            self.entry_smtp_pw,
            self.entry_smtp_from,
            self.entry_smtp_to,
            self.chk_smtp_tls,
        ):
            widget.configure(state=smtp_state)

    def _current_config(self) -> NotificationConfig:
        try:
            port = int(self.var_smtp_port.get().strip() or "587")
        except ValueError:
            port = 587
        return NotificationConfig(
            desktop_enabled=bool(self.var_desktop.get()),
            webhook_type=self.var_webhook_type.get().strip().lower(),
            webhook_url=self.var_webhook_url.get().strip(),
            telegram_chat_id=self.var_chat_id.get().strip(),
            only_on_alert=bool(self.var_only_alert.get()),
            smtp_host=self.var_smtp_host.get().strip(),
            smtp_port=port,
            smtp_user=self.var_smtp_user.get().strip(),
            smtp_password=self.var_smtp_pw.get(),
            smtp_from=self.var_smtp_from.get().strip(),
            smtp_to=self.var_smtp_to.get().strip(),
            smtp_use_tls=bool(self.var_smtp_tls.get()),
        )

    def _on_test(self) -> None:
        cfg = self._current_config()
        if cfg.desktop_enabled:
            send_desktop_notification("SSH Server Updater", "Test notification from Settings.")
        if cfg.webhook_type != "none":
            ok, msg = send_webhook(cfg, "SSH Server Updater", "Test alert from Settings.")
            if ok:
                messagebox.showinfo("Test Sent", msg, parent=self)
            else:
                messagebox.showerror("Test Failed", msg, parent=self)
        elif cfg.desktop_enabled:
            messagebox.showinfo("Test Sent", "Desktop notification sent.", parent=self)
        else:
            messagebox.showinfo("Nothing Enabled", "Enable desktop or alert provider first.", parent=self)

    def _on_save(self) -> None:
        selected_days = tuple(day for day in WEEKDAYS if self.var_maint_days[day].get())
        maint_win = MaintenanceWindow(
            enabled=bool(self.var_maint_enabled.get()),
            start_hhmm=self.var_maint_start.get().strip(),
            end_hhmm=self.var_maint_end.get().strip(),
            days=selected_days,
        )
        try:
            save_maintenance_window(self.db, maint_win)
        except ValueError as exc:
            messagebox.showerror("Invalid Maintenance Window", str(exc), parent=self)
            return

        current_ssh = load_ssh_runtime_settings(self.db)
        try:
            ssh_settings = SshRuntimeSettings(
                connect_timeout=int(self.var_ssh_timeout.get().strip()),
                max_retries=int(self.var_ssh_retries.get().strip()),
                retry_delay_sec=current_ssh.retry_delay_sec,
                server_alive_interval=current_ssh.server_alive_interval,
            )
            save_ssh_runtime_settings(self.db, ssh_settings)
        except ValueError as exc:
            messagebox.showerror("Invalid SSH Settings", str(exc), parent=self)
            return

        try:
            ht = HealthThresholds(
                disk_warn_pct=int(self.var_disk_warn.get().strip()),
                disk_crit_pct=int(self.var_disk_crit.get().strip()),
                mem_warn_pct=int(self.var_mem_warn.get().strip()),
                mem_crit_pct=int(self.var_mem_crit.get().strip()),
                ssl_warn_days=int(self.var_ssl_warn.get().strip()),
                ssl_crit_days=int(self.var_ssl_crit.get().strip()),
                alert_cooldown_min=int(self.var_cooldown.get().strip()),
            )
            save_health_thresholds(self.db, ht)
        except ValueError as exc:
            messagebox.showerror("Invalid Health Thresholds", str(exc), parent=self)
            return

        save_notification_config(self.db, self._current_config())
        self.saved = True
        self.destroy()

    def _on_export_profile(self) -> None:
        file_path = filedialog.asksaveasfilename(
            parent=self,
            title="Export Profile JSON (No Passwords)",
            defaultextension=".json",
            initialfile="ssh-updater-profile.json",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if not file_path:
            return
        try:
            count = export_profile(self.db, Path(file_path))
            messagebox.showinfo(
                "Profile Exported",
                f"Exported {count} server(s) to:\n{file_path}\n\nNote: Passwords and webhook tokens are excluded.",
                parent=self,
            )
        except Exception as exc:
            messagebox.showerror("Export Failed", str(exc), parent=self)

    def _on_import_profile(self) -> None:
        file_path = filedialog.askopenfilename(
            parent=self,
            title="Import Profile JSON",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if not file_path:
            return
        overwrite = messagebox.askyesno(
            "Overwrite Existing Servers?",
            "Update non-password settings on aliases that already exist?\n\n"
            "Click 'Yes' to update existing aliases (existing passwords stay intact).\n"
            "Click 'No' to only add new aliases.",
            parent=self,
        )
        try:
            added, updated = import_profile(self.db, Path(file_path), overwrite_existing=overwrite)
            self.profile_imported = True
            messagebox.showinfo(
                "Profile Imported",
                f"Import complete: {added} added, {updated} updated.",
                parent=self,
            )
        except Exception as exc:
            messagebox.showerror("Import Failed", str(exc), parent=self)
