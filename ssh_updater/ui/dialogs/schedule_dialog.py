"""Modal dialog for managing OS Task Scheduler / cron headless schedules."""

import tkinter as tk
from tkinter import messagebox, ttk

from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.infrastructure.scheduler import (
    ScheduleSpec,
    install_schedule,
    query_schedule,
    remove_schedule,
)
from ssh_updater.ui.dialogs.common import center_dialog
from ssh_updater.ui.theme import (
    BG_CANVAS,
    BG_SURFACE,
    FG_MUTED,
    FG_PRIMARY,
    FONT_SECTION,
    FONT_SMALL,
    FONT_UI,
    apply_dark_titlebar,
    make_button,
    make_entry,
)


class ScheduleDialog(tk.Toplevel):
    """Modal dialog for managing OS Task Scheduler / cron headless schedules."""

    def __init__(self, parent: tk.Tk, db: DatabaseStore, groups: list[str]) -> None:
        super().__init__(parent)
        self.db = db
        self._groups = ["All Groups", *[g for g in groups if g]]

        self.var_cadence = tk.StringVar(value=db.get_setting("sched_cadence", "daily") or "daily")
        self.var_time = tk.StringVar(value=db.get_setting("sched_time", "03:00") or "03:00")
        self.var_weekday = tk.StringVar(value=db.get_setting("sched_weekday", "SUN") or "SUN")
        self.var_group = tk.StringVar(value=db.get_setting("sched_group", "All Groups") or "All Groups")
        self.var_check_only = tk.BooleanVar(value=db.get_setting("sched_check_only", "1") == "1")
        self.var_security_only = tk.BooleanVar(value=db.get_setting("sched_security_only", "0") == "1")
        self.var_canary = tk.BooleanVar(value=db.get_setting("sched_canary", "0") == "1")
        self.var_stop_on_error = tk.BooleanVar(value=db.get_setting("sched_stop_on_error", "0") == "1")
        self.var_notify = tk.BooleanVar(value=db.get_setting("sched_notify", "1") == "1")
        self.var_status = tk.StringVar(value="Checking schedule status...")

        self.title("Scheduled Automation")
        self.configure(bg=BG_SURFACE)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self._build_dialog()
        self._refresh_status()
        self._sync_fields()
        apply_dark_titlebar(self)
        self.bind("<Escape>", lambda _e: self.destroy())
        center_dialog(self, parent)

    def _build_dialog(self) -> None:
        body = tk.Frame(self, bg=BG_SURFACE, padx=22, pady=18)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(0, weight=1)
        body.grid_columnconfigure(1, weight=1)

        tk.Label(
            body,
            text="OS Task Scheduler / Cron Setup",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))

        tk.Label(
            body,
            textvariable=self.var_status,
            bg=BG_CANVAS,
            fg=FG_MUTED,
            font=FONT_SMALL,
            anchor="w",
            padx=10,
            pady=6,
        ).grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 12))

        tk.Label(body, text="Frequency", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL, anchor="w").grid(
            row=2, column=0, sticky="ew", padx=(0, 8), pady=(0, 4)
        )
        tk.Label(body, text="Time (HH:MM 24h)", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL, anchor="w").grid(
            row=2, column=1, sticky="ew", pady=(0, 4)
        )

        self.combo_cadence = ttk.Combobox(
            body,
            textvariable=self.var_cadence,
            values=("daily", "weekly", "hourly"),
            state="readonly",
            style="Modern.TCombobox",
            width=16,
        )
        self.combo_cadence.grid(row=3, column=0, sticky="ew", padx=(0, 8), pady=(0, 10))
        self.combo_cadence.bind("<<ComboboxSelected>>", lambda _e: self._sync_fields())

        self.entry_time = make_entry(body, self.var_time, width=16)
        self.entry_time.grid(row=3, column=1, sticky="ew", ipady=4, pady=(0, 10))

        tk.Label(body, text="Weekday (weekly only)", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL, anchor="w").grid(
            row=4, column=0, sticky="ew", padx=(0, 8), pady=(0, 4)
        )
        tk.Label(body, text="Target Group", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL, anchor="w").grid(
            row=4, column=1, sticky="ew", pady=(0, 4)
        )

        self.combo_weekday = ttk.Combobox(
            body,
            textvariable=self.var_weekday,
            values=("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"),
            state="readonly",
            style="Modern.TCombobox",
            width=16,
        )
        self.combo_weekday.grid(row=5, column=0, sticky="ew", padx=(0, 8), pady=(0, 12))

        self.combo_group = ttk.Combobox(
            body,
            textvariable=self.var_group,
            values=self._groups,
            state="readonly",
            style="Modern.TCombobox",
            width=18,
        )
        self.combo_group.grid(row=5, column=1, sticky="ew", pady=(0, 12))

        checks = [
            ("Check only (dry-run, do not install)", self.var_check_only),
            ("Security updates only", self.var_security_only),
            ("Canary first server (halt batch if first fails)", self.var_canary),
            ("Stop on first error", self.var_stop_on_error),
            ("Send configured desktop/webhook notifications", self.var_notify),
        ]
        next_row = 6
        for text, var in checks:
            tk.Checkbutton(
                body,
                text=text,
                variable=var,
                bg=BG_SURFACE,
                fg=FG_PRIMARY,
                selectcolor=BG_CANVAS,
                activebackground=BG_SURFACE,
                activeforeground=FG_PRIMARY,
                font=FONT_UI,
            ).grid(row=next_row, column=0, columnspan=2, sticky="w", pady=(0, 4))
            next_row += 1

        btn_bar = tk.Frame(body, bg=BG_SURFACE)
        btn_bar.grid(row=next_row, column=0, columnspan=2, sticky="ew", pady=(12, 0))

        make_button(btn_bar, "Remove Schedule", self._on_remove, variant="danger", padx=12, pady=6).pack(
            side="left"
        )
        make_button(btn_bar, "Save Schedule", self._on_save, variant="primary", padx=14, pady=6).pack(
            side="right"
        )
        make_button(btn_bar, "Close", self.destroy, variant="secondary", padx=12, pady=6).pack(
            side="right", padx=(0, 8)
        )

    def _sync_fields(self) -> None:
        cadence = self.var_cadence.get().strip().lower()
        self.combo_weekday.configure(state="readonly" if cadence == "weekly" else "disabled")
        self.entry_time.configure(state="disabled" if cadence == "hourly" else "normal")

    def _refresh_status(self) -> None:
        _active, msg = query_schedule()
        self.var_status.set(msg)

    def _on_save(self) -> None:
        group_val = self.var_group.get().strip()
        spec = ScheduleSpec(
            cadence=self.var_cadence.get().strip().lower(),
            time_hhmm=self.var_time.get().strip(),
            weekday=self.var_weekday.get().strip().upper(),
            group="" if group_val == "All Groups" else group_val,
            check_only=bool(self.var_check_only.get()),
            security_only=bool(self.var_security_only.get()),
            canary=bool(self.var_canary.get()),
            stop_on_error=bool(self.var_stop_on_error.get()),
            notify=bool(self.var_notify.get()),
        )
        try:
            ok, msg = install_schedule(spec)
        except ValueError as exc:
            messagebox.showerror("Invalid Schedule", str(exc), parent=self)
            return

        if ok:
            self.db.set_setting("sched_cadence", spec.cadence)
            self.db.set_setting("sched_time", spec.time_hhmm)
            self.db.set_setting("sched_weekday", spec.weekday)
            self.db.set_setting("sched_group", group_val or "All Groups")
            self.db.set_setting("sched_check_only", "1" if spec.check_only else "0")
            self.db.set_setting("sched_security_only", "1" if spec.security_only else "0")
            self.db.set_setting("sched_canary", "1" if spec.canary else "0")
            self.db.set_setting("sched_stop_on_error", "1" if spec.stop_on_error else "0")
            self.db.set_setting("sched_notify", "1" if spec.notify else "0")
            self._refresh_status()
            messagebox.showinfo("Schedule Saved", msg, parent=self)
        else:
            messagebox.showerror("Scheduler Error", msg, parent=self)

    def _on_remove(self) -> None:
        ok, msg = remove_schedule()
        self._refresh_status()
        if ok:
            messagebox.showinfo("Schedule Removed", msg, parent=self)
        else:
            messagebox.showerror("Scheduler Notice", msg, parent=self)
