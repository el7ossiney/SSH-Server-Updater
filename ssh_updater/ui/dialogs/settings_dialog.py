"""Modal dialog for notifications, maintenance window, and profile backups."""

from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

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
    """Modal dialog for configuring desktop notifications and HTTPS webhooks."""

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
        outer = tk.Frame(self, bg=BG_SURFACE, padx=22, pady=18)
        outer.pack(fill="both", expand=True)
        outer.grid_columnconfigure(0, weight=1)
        outer.grid_columnconfigure(1, weight=1)

        left_col = tk.Frame(outer, bg=BG_SURFACE)
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 18))
        left_col.grid_columnconfigure(0, weight=1)

        right_col = tk.Frame(outer, bg=BG_SURFACE)
        right_col.grid(row=0, column=1, sticky="nsew")
        right_col.grid_columnconfigure(0, weight=1)

        tk.Label(
            left_col,
            text="Notifications & Alerts",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10))

        tk.Checkbutton(
            left_col,
            text="Show OS desktop notification when batch finishes",
            variable=self.var_desktop,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 6))

        tk.Checkbutton(
            left_col,
            text="Notify only on failures or alert thresholds",
            variable=self.var_only_alert,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(0, 10))

        tk.Label(left_col, text="Webhook Provider", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL, anchor="w").grid(
            row=3, column=0, columnspan=2, sticky="ew", pady=(0, 4)
        )
        self.combo_type = ttk.Combobox(
            left_col,
            textvariable=self.var_webhook_type,
            values=list(WEBHOOK_TYPES),
            state="readonly",
            style="Modern.TCombobox",
            width=34,
        )
        self.combo_type.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        self.combo_type.bind("<<ComboboxSelected>>", lambda _e: self._sync_fields())

        self.lbl_url = tk.Label(
            left_col,
            text="Webhook URL (Discord/Slack) or Telegram Bot Token",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
            anchor="w",
        )
        self.lbl_url.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(0, 4))

        self.entry_url = make_entry(left_col, self.var_webhook_url, show="•", width=30)
        self.entry_url.grid(row=6, column=0, sticky="ew", ipady=4, padx=(0, 8), pady=(0, 10))

        self.chk_show_url = tk.Checkbutton(
            left_col,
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
        self.chk_show_url.grid(row=6, column=1, sticky="w", pady=(0, 10))

        self.lbl_chat = tk.Label(
            left_col,
            text="Telegram Chat ID",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
            anchor="w",
        )
        self.lbl_chat.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(0, 4))

        self.entry_chat = make_entry(left_col, self.var_chat_id, width=34)
        self.entry_chat.grid(row=8, column=0, columnspan=2, sticky="ew", ipady=4, pady=(0, 12))

        make_button(left_col, "Send Test Alert", self._on_test, variant="secondary", padx=12, pady=6).grid(
            row=9, column=0, sticky="w"
        )

        # Right column: SSH Connection + Maintenance Window + Profile Backup
        tk.Label(
            right_col,
            text="SSH Connection",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", pady=(0, 8))

        ssh_row = tk.Frame(right_col, bg=BG_SURFACE)
        ssh_row.grid(row=1, column=0, sticky="ew", pady=(0, 14))
        tk.Label(ssh_row, text="Connect Timeout (5-60s):", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.entry_ssh_timeout = make_entry(ssh_row, self.var_ssh_timeout, width=6)
        self.entry_ssh_timeout.pack(side="left", ipady=3, padx=(0, 14))

        tk.Label(ssh_row, text="Transient Retries (0-2):", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        self.combo_ssh_retries = ttk.Combobox(
            ssh_row,
            textvariable=self.var_ssh_retries,
            values=("0", "1", "2"),
            state="readonly",
            style="Modern.TCombobox",
            width=4,
        )
        self.combo_ssh_retries.pack(side="left")

        tk.Frame(right_col, bg=BORDER, height=1).grid(row=2, column=0, sticky="ew", pady=(0, 10))
        tk.Label(
            right_col,
            text="Maintenance Window (Auto/Headless Safety)",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=3, column=0, sticky="ew", pady=(0, 6))

        tk.Checkbutton(
            right_col,
            text="Only allow automatic updates inside maintenance window",
            variable=self.var_maint_enabled,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=4, column=0, sticky="w", pady=(0, 8))

        times_row = tk.Frame(right_col, bg=BG_SURFACE)
        times_row.grid(row=5, column=0, sticky="ew", pady=(0, 8))
        tk.Label(times_row, text="Start (HH:MM):", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        make_entry(times_row, self.var_maint_start, width=8).pack(side="left", ipady=3, padx=(0, 14))
        tk.Label(times_row, text="End (HH:MM):", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        make_entry(times_row, self.var_maint_end, width=8).pack(side="left", ipady=3)

        days_row = tk.Frame(right_col, bg=BG_SURFACE)
        days_row.grid(row=6, column=0, sticky="w", pady=(0, 14))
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
            ).pack(side="left", padx=(0, 4))

        tk.Frame(right_col, bg=BORDER, height=1).grid(row=7, column=0, sticky="ew", pady=(0, 10))
        tk.Label(
            right_col,
            text="Profile Backup & Restore (No Passwords)",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=8, column=0, sticky="ew", pady=(0, 8))

        backup_bar = tk.Frame(right_col, bg=BG_SURFACE)
        backup_bar.grid(row=9, column=0, sticky="ew")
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

        tk.Frame(outer, bg=BORDER, height=1).grid(row=1, column=0, columnspan=2, sticky="ew", pady=(14, 12))
        btn_bar = tk.Frame(outer, bg=BG_SURFACE)
        btn_bar.grid(row=2, column=0, columnspan=2, sticky="ew")

        make_button(btn_bar, "Save", self._on_save, variant="primary", padx=16, pady=6).pack(
            side="right"
        )
        make_button(btn_bar, "Cancel", self.destroy, variant="secondary", padx=14, pady=6).pack(
            side="right", padx=(0, 8)
        )

    def _sync_fields(self) -> None:
        wtype = self.var_webhook_type.get().strip().lower()
        url_state = "disabled" if wtype == "none" else "normal"
        chat_state = "normal" if wtype == "telegram" else "disabled"
        self.entry_url.configure(state=url_state)
        self.chk_show_url.configure(state=url_state)
        self.entry_chat.configure(state=chat_state)

    def _current_config(self) -> NotificationConfig:
        return NotificationConfig(
            desktop_enabled=bool(self.var_desktop.get()),
            webhook_type=self.var_webhook_type.get().strip().lower(),
            webhook_url=self.var_webhook_url.get().strip(),
            telegram_chat_id=self.var_chat_id.get().strip(),
            only_on_alert=bool(self.var_only_alert.get()),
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
            messagebox.showinfo("Nothing Enabled", "Enable desktop or webhook notifications first.", parent=self)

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
