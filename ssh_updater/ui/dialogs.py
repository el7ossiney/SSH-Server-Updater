"""Modern modal dialogs for adding/editing servers and importing ~/.ssh/config."""

from dataclasses import dataclass, field
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from ssh_updater.domain.distros import (
    get_distro,
    get_distro_by_label,
    list_distro_labels,
    parse_exclude_packages,
)
from ssh_updater.domain.maintenance import (
    WEEKDAYS,
    MaintenanceWindow,
    load_maintenance_window,
    save_maintenance_window,
)
from ssh_updater.domain.models import ServerTarget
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
from ssh_updater.infrastructure.scheduler import (
    ScheduleSpec,
    install_schedule,
    query_schedule,
    remove_schedule,
)
from ssh_updater.infrastructure.ssh_config_parser import SshConfigHost
from ssh_updater.ui.theme import (
    BG_CANVAS,
    BG_RAIL,
    BG_SURFACE,
    BG_TERMINAL,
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


DEFAULT_GROUPS = ("General", "Production", "Staging", "HomeLab")


@dataclass
class ServerFormResult:
    """Validated values submitted from ServerDialog."""

    alias: str
    sudo_password: str | None
    enabled: bool
    notes: str
    distro: str
    group_name: str
    autoremove: bool
    security_only: bool
    health_check_cmd: str
    pre_update_cmd: str
    exclude_packages: list[str] = field(default_factory=list)


class ServerDialog(tk.Toplevel):
    """Modal dialog for adding or editing a server stored in SQLite."""

    def __init__(
        self,
        parent: tk.Tk,
        existing: ServerTarget | None = None,
        existing_groups: list[str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.existing = existing
        self.result: ServerFormResult | None = None

        self.title("Edit Server" if existing else "Add Server")
        self.configure(bg=BG_SURFACE)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        groups: list[str] = list(DEFAULT_GROUPS)
        for g in existing_groups or []:
            if g and g not in groups:
                groups.append(g)
        self._group_choices = groups

        self.var_alias = tk.StringVar(value=existing.alias if existing else "")
        self.var_group = tk.StringVar(value=existing.group_name if existing else "General")
        self.var_distro = tk.StringVar(
            value=get_distro(existing.distro if existing else "auto").label
        )
        self.var_password = tk.StringVar(value="")
        self.var_show_pw = tk.BooleanVar(value=False)
        self.var_clear_pw = tk.BooleanVar(value=False)
        self.var_autoremove = tk.BooleanVar(value=existing.autoremove if existing else False)
        self.var_security_only = tk.BooleanVar(value=existing.security_only if existing else False)
        self.var_pre_update_cmd = tk.StringVar(value=existing.pre_update_cmd if existing else "")
        self.var_health_cmd = tk.StringVar(value=existing.health_check_cmd if existing else "")
        self.var_exclude_pkgs = tk.StringVar(
            value=", ".join(existing.exclude_packages) if (existing and existing.exclude_packages) else ""
        )
        self.var_enabled = tk.BooleanVar(value=existing.enabled if existing else True)
        self.var_notes = tk.StringVar(value=existing.notes if existing else "")

        self._build_dialog()
        apply_dark_titlebar(self)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.bind("<Return>", lambda _e: self._on_submit())

        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(0, px)}+{max(0, py)}")
        self.entry_alias.focus_set()

    def _build_dialog(self) -> None:
        body = tk.Frame(self, bg=BG_SURFACE, padx=22, pady=18)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(0, weight=1)

        tk.Label(
            body,
            text="Edit Server Configuration" if self.existing else "Add New Server",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 12))

        tk.Label(
            body,
            text="SSH Alias (from ~/.ssh/config)",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
            anchor="w",
        ).grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 4))

        self.entry_alias = make_entry(body, self.var_alias, width=38)
        self.entry_alias.grid(row=2, column=0, columnspan=2, sticky="ew", ipady=4, pady=(0, 10))

        row_two = tk.Frame(body, bg=BG_SURFACE)
        row_two.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        row_two.grid_columnconfigure(0, weight=1)
        row_two.grid_columnconfigure(1, weight=1)

        tk.Label(
            row_two, text="Group (pick or type new)", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL, anchor="w"
        ).grid(row=0, column=0, sticky="ew", padx=(0, 8), pady=(0, 4))
        tk.Label(
            row_two, text="Linux Distribution", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL, anchor="w"
        ).grid(row=0, column=1, sticky="ew", pady=(0, 4))

        self.combo_group = ttk.Combobox(
            row_two,
            textvariable=self.var_group,
            values=self._group_choices,
            style="Modern.TCombobox",
            width=16,
        )
        self.combo_group.grid(row=1, column=0, sticky="ew", padx=(0, 8))

        self.combo_distro = ttk.Combobox(
            row_two,
            textvariable=self.var_distro,
            values=list_distro_labels(),
            state="readonly",
            style="Modern.TCombobox",
            width=24,
        )
        self.combo_distro.grid(row=1, column=1, sticky="ew")

        pw_label = (
            "Sudo Password (leave blank to keep existing)"
            if self.existing is not None
            else "Sudo Password (optional if NOPASSWD / root)"
        )
        tk.Label(body, text=pw_label, bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL, anchor="w").grid(
            row=4, column=0, columnspan=2, sticky="ew", pady=(0, 4)
        )

        self.entry_pw = make_entry(body, self.var_password, show="•", width=32)
        self.entry_pw.grid(row=5, column=0, sticky="ew", ipady=4, padx=(0, 8), pady=(0, 6))

        tk.Checkbutton(
            body,
            text="Show",
            variable=self.var_show_pw,
            command=lambda: self.entry_pw.configure(show="" if self.var_show_pw.get() else "•"),
            bg=BG_SURFACE,
            fg=FG_MUTED,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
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
                bg=BG_SURFACE,
                fg=FG_MUTED,
                selectcolor=BG_CANVAS,
                activebackground=BG_SURFACE,
                activeforeground=FG_PRIMARY,
                font=FONT_SMALL,
            ).grid(row=next_row, column=0, columnspan=2, sticky="w", pady=(0, 8))
            next_row += 1

        tk.Label(body, text="Notes (optional)", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL, anchor="w").grid(
            row=next_row, column=0, columnspan=2, sticky="ew", pady=(2, 4)
        )
        next_row += 1

        self.entry_notes = make_entry(body, self.var_notes, width=38)
        self.entry_notes.grid(row=next_row, column=0, columnspan=2, sticky="ew", ipady=4, pady=(0, 10))
        next_row += 1

        tk.Label(
            body,
            text="Pre-Update Hook (optional, e.g. backup or maintenance mode)",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
            anchor="w",
        ).grid(row=next_row, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        next_row += 1

        self.entry_pre_update = make_entry(body, self.var_pre_update_cmd, width=38)
        self.entry_pre_update.grid(row=next_row, column=0, columnspan=2, sticky="ew", ipady=4, pady=(0, 10))
        next_row += 1

        tk.Label(
            body,
            text="Post-Update Health Check (optional, e.g. systemctl is-active nginx)",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
            anchor="w",
        ).grid(row=next_row, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        next_row += 1

        self.entry_health = make_entry(body, self.var_health_cmd, width=38)
        self.entry_health.grid(row=next_row, column=0, columnspan=2, sticky="ew", ipady=4, pady=(0, 10))
        next_row += 1

        tk.Label(
            body,
            text="Exclude Packages (optional, comma-separated, e.g. postgresql, docker-ce)",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
            anchor="w",
        ).grid(row=next_row, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        next_row += 1

        self.entry_exclude_pkgs = make_entry(body, self.var_exclude_pkgs, width=38)
        self.entry_exclude_pkgs.grid(row=next_row, column=0, columnspan=2, sticky="ew", ipady=4, pady=(0, 10))
        next_row += 1

        tk.Checkbutton(
            body,
            text="Security updates only (where supported)",
            variable=self.var_security_only,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=next_row, column=0, columnspan=2, sticky="w", pady=(0, 4))
        next_row += 1

        tk.Checkbutton(
            body,
            text="Auto-remove unused packages after upgrade (autoremove)",
            variable=self.var_autoremove,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=next_row, column=0, columnspan=2, sticky="w", pady=(0, 4))
        next_row += 1

        tk.Checkbutton(
            body,
            text="Enabled (include in Run All / Group & scheduled runs)",
            variable=self.var_enabled,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=next_row, column=0, columnspan=2, sticky="w", pady=(0, 16))
        next_row += 1

        btn_bar = tk.Frame(body, bg=BG_SURFACE)
        btn_bar.grid(row=next_row, column=0, columnspan=2, sticky="e")

        make_button(btn_bar, "Cancel", self.destroy, variant="secondary", padx=14, pady=6).pack(
            side="left", padx=(0, 8)
        )
        make_button(btn_bar, "Save Server", self._on_submit, variant="primary", padx=16, pady=6).pack(
            side="left"
        )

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

        try:
            excludes = parse_exclude_packages(self.var_exclude_pkgs.get())
        except ValueError as exc:
            messagebox.showerror("Validation Error", str(exc), parent=self)
            return

        group_name = self.var_group.get().strip() or "General"
        distro_key = get_distro_by_label(self.var_distro.get()).key
        self.result = ServerFormResult(
            alias=alias,
            sudo_password=pw_value,
            enabled=bool(self.var_enabled.get()),
            notes=self.var_notes.get().strip(),
            distro=distro_key,
            group_name=group_name,
            autoremove=bool(self.var_autoremove.get()),
            security_only=bool(self.var_security_only.get()),
            health_check_cmd=self.var_health_cmd.get().strip(),
            pre_update_cmd=self.var_pre_update_cmd.get().strip(),
            exclude_packages=excludes,
        )
        self.destroy()


class ImportSshConfigDialog(tk.Toplevel):
    """Modal dialog for importing SSH aliases discovered in ~/.ssh/config."""

    def __init__(
        self,
        parent: tk.Tk,
        discovered: list[SshConfigHost],
        existing_aliases: set[str],
        existing_groups: list[str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.discovered = discovered
        self.existing_aliases = existing_aliases
        self.result: list[tuple[str, str, str, str]] | None = None

        groups: list[str] = list(DEFAULT_GROUPS)
        for g in existing_groups or []:
            if g and g not in groups:
                groups.append(g)
        self._group_choices = groups

        self.title("Import from ~/.ssh/config")
        self.configure(bg=BG_SURFACE)
        self.resizable(True, True)
        self.minsize(500, 460)
        self.transient(parent)
        self.grab_set()

        self.check_vars: list[tuple[str, tk.BooleanVar, bool]] = []
        self.var_group = tk.StringVar(value="General")
        self.var_distro = tk.StringVar(value=get_distro("auto").label)
        self.var_sudo_pw = tk.StringVar(value="")
        self.var_show_pw = tk.BooleanVar(value=False)

        self._build_dialog()
        apply_dark_titlebar(self)
        self.bind("<Escape>", lambda _e: self.destroy())

        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"560x530+{max(0, px)}+{max(0, py)}")

    def _build_dialog(self) -> None:
        body = tk.Frame(self, bg=BG_SURFACE, padx=18, pady=16)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(2, weight=1)

        tk.Label(
            body,
            text="Select SSH aliases found in ~/.ssh/config",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", pady=(0, 8))

        sel_bar = tk.Frame(body, bg=BG_SURFACE)
        sel_bar.grid(row=1, column=0, sticky="ew", pady=(0, 8))

        make_button(sel_bar, "Select All", lambda: self._set_all(True), padx=10, pady=4).pack(
            side="left", padx=(0, 6)
        )
        make_button(sel_bar, "Select None", lambda: self._set_all(False), padx=10, pady=4).pack(
            side="left"
        )

        list_wrap = tk.Frame(body, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        list_wrap.grid(row=2, column=0, sticky="nsew", pady=(0, 12))
        list_wrap.grid_rowconfigure(0, weight=1)
        list_wrap.grid_columnconfigure(0, weight=1)

        canvas = tk.Canvas(list_wrap, bg=BG_TERMINAL, highlightthickness=0, borderwidth=0)
        canvas.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(list_wrap, orient="vertical", command=canvas.yview, style="Vertical.TScrollbar")
        scroll.grid(row=0, column=1, sticky="ns")
        canvas.configure(yscrollcommand=scroll.set)

        inner = tk.Frame(canvas, bg=BG_TERMINAL, padx=10, pady=8)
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
            tk.Checkbutton(
                inner,
                text=label,
                variable=var,
                state="disabled" if already else "normal",
                bg=BG_TERMINAL,
                fg=FG_MUTED if already else FG_PRIMARY,
                disabledforeground="#475569",
                selectcolor=BG_RAIL,
                activebackground=BG_TERMINAL,
                activeforeground=FG_PRIMARY,
                anchor="w",
                font=FONT_UI,
            ).pack(fill="x", anchor="w", pady=2)
            self.check_vars.append((host.alias, var, already))

        opts = tk.Frame(body, bg=BG_SURFACE)
        opts.grid(row=3, column=0, sticky="ew", pady=(0, 14))
        opts.grid_columnconfigure(1, weight=1)

        tk.Label(opts, text="Group:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=0, column=0, sticky="w", padx=(0, 8), pady=4
        )
        ttk.Combobox(
            opts,
            textvariable=self.var_group,
            values=self._group_choices,
            style="Modern.TCombobox",
        ).grid(row=0, column=1, columnspan=2, sticky="ew", pady=4)

        tk.Label(opts, text="Distribution:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=4
        )
        ttk.Combobox(
            opts,
            textvariable=self.var_distro,
            values=list_distro_labels(),
            state="readonly",
            style="Modern.TCombobox",
        ).grid(row=1, column=1, columnspan=2, sticky="ew", pady=4)

        tk.Label(opts, text="Shared Sudo Password:", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).grid(
            row=2, column=0, sticky="w", padx=(0, 8), pady=4
        )
        self.entry_pw = make_entry(opts, self.var_sudo_pw, show="•", width=26)
        self.entry_pw.grid(row=2, column=1, sticky="ew", ipady=4, padx=(0, 8), pady=4)

        tk.Checkbutton(
            opts,
            text="Show",
            variable=self.var_show_pw,
            command=lambda: self.entry_pw.configure(show="" if self.var_show_pw.get() else "•"),
            bg=BG_SURFACE,
            fg=FG_MUTED,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=2, column=2, sticky="w", pady=4)

        btn_bar = tk.Frame(body, bg=BG_SURFACE)
        btn_bar.grid(row=4, column=0, sticky="e")

        make_button(btn_bar, "Cancel", self.destroy, variant="secondary", padx=14, pady=6).pack(
            side="left", padx=(0, 8)
        )
        make_button(btn_bar, "Import Selected", self._on_import, variant="primary", padx=16, pady=6).pack(
            side="left"
        )

    def _set_all(self, value: bool) -> None:
        for _alias, var, already in self.check_vars:
            if not already:
                var.set(value)

    def _on_import(self) -> None:
        group_name = self.var_group.get().strip() or "General"
        distro_key = get_distro_by_label(self.var_distro.get()).key
        sudo_pw = self.var_sudo_pw.get()
        selected = [
            (alias, sudo_pw, distro_key, group_name)
            for alias, var, already in self.check_vars
            if not already and var.get()
        ]
        if not selected:
            messagebox.showinfo(
                "No Servers Selected",
                "Select at least one new alias to import.",
                parent=self,
            )
            return
        self.result = selected
        self.destroy()


class ManageGroupsDialog(tk.Toplevel):
    """Modal dialog for creating, renaming, and deleting server groups."""

    def __init__(self, parent: tk.Tk, db: DatabaseStore) -> None:
        super().__init__(parent)
        self.db = db
        self._group_names: list[str] = []

        self.title("Manage Server Groups")
        self.configure(bg=BG_SURFACE)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self.var_new_group = tk.StringVar()
        self._build_dialog()
        self._refresh_list()
        apply_dark_titlebar(self)
        self.bind("<Escape>", lambda _e: self.destroy())

        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(0, px)}+{max(0, py)}")
        self.entry_new.focus_set()

    def _build_dialog(self) -> None:
        body = tk.Frame(self, bg=BG_SURFACE, padx=20, pady=18)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(0, weight=1)

        tk.Label(
            body,
            text="Manage Server Groups",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", pady=(0, 10))

        create_row = tk.Frame(body, bg=BG_SURFACE)
        create_row.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        create_row.grid_columnconfigure(0, weight=1)

        self.entry_new = make_entry(create_row, self.var_new_group, width=28)
        self.entry_new.grid(row=0, column=0, sticky="ew", ipady=4, padx=(0, 8))
        self.entry_new.bind("<Return>", lambda _e: self._on_create())

        make_button(create_row, "+ Create", self._on_create, variant="primary", padx=12, pady=5).grid(
            row=0, column=1
        )

        list_wrap = tk.Frame(body, bg=BG_TERMINAL, highlightthickness=1, highlightbackground=BORDER)
        list_wrap.grid(row=2, column=0, sticky="nsew", pady=(0, 12))
        list_wrap.grid_rowconfigure(0, weight=1)
        list_wrap.grid_columnconfigure(0, weight=1)

        self.listbox = tk.Listbox(
            list_wrap,
            bg=BG_TERMINAL,
            fg=FG_PRIMARY,
            selectbackground="#1d4ed8",
            selectforeground=FG_PRIMARY,
            activestyle="none",
            borderwidth=0,
            highlightthickness=0,
            height=9,
            width=38,
            font=FONT_UI,
            exportselection=False,
        )
        self.listbox.grid(row=0, column=0, sticky="nsew", padx=6, pady=6)
        self.listbox.bind("<<ListboxSelect>>", lambda _e: self._sync_buttons())

        scroll = ttk.Scrollbar(list_wrap, orient="vertical", command=self.listbox.yview, style="Vertical.TScrollbar")
        scroll.grid(row=0, column=1, sticky="ns")
        self.listbox.configure(yscrollcommand=scroll.set)

        actions = tk.Frame(body, bg=BG_SURFACE)
        actions.grid(row=3, column=0, sticky="ew")

        self.btn_rename = make_button(actions, "Rename", self._on_rename, padx=12, pady=5)
        self.btn_rename.pack(side="left", padx=(0, 6))

        self.btn_delete = make_button(actions, "Delete", self._on_delete, variant="danger", padx=12, pady=5)
        self.btn_delete.pack(side="left")

        make_button(actions, "Close", self.destroy, variant="secondary", padx=14, pady=5).pack(side="right")

    def _refresh_list(self, select_name: str | None = None) -> None:
        counts = self.db.list_group_counts()
        self._group_names = [name for name, _cnt in counts]
        self.listbox.delete(0, tk.END)
        for name, cnt in counts:
            suffix = "server" if cnt == 1 else "servers"
            self.listbox.insert(tk.END, f"{name}  ({cnt} {suffix})")

        if select_name:
            for idx, name in enumerate(self._group_names):
                if name.lower() == select_name.lower():
                    self.listbox.selection_set(idx)
                    self.listbox.activate(idx)
                    break
        self._sync_buttons()

    def _selected_group(self) -> str | None:
        sel = self.listbox.curselection()
        if not sel or sel[0] >= len(self._group_names):
            return None
        return self._group_names[sel[0]]

    def _sync_buttons(self) -> None:
        selected = self._selected_group()
        can_modify = bool(selected and selected.lower() != "general")
        state = "normal" if can_modify else "disabled"
        self.btn_rename.configure(state=state)
        self.btn_delete.configure(state=state)

    def _on_create(self) -> None:
        name = self.var_new_group.get().strip()
        try:
            created = self.db.add_group(name)
            self.var_new_group.set("")
            self._refresh_list(select_name=created)
        except Exception as exc:
            messagebox.showerror("Cannot Create Group", str(exc), parent=self)

    def _on_rename(self) -> None:
        selected = self._selected_group()
        if not selected:
            return
        new_name = simpledialog.askstring(
            "Rename Group",
            f"Enter new name for '{selected}':",
            initialvalue=selected,
            parent=self,
        )
        if new_name is None:
            return
        try:
            self.db.rename_group(selected, new_name)
            self._refresh_list(select_name=new_name.strip())
        except Exception as exc:
            messagebox.showerror("Cannot Rename Group", str(exc), parent=self)

    def _on_delete(self) -> None:
        selected = self._selected_group()
        if not selected:
            return
        if not messagebox.askyesno(
            "Delete Group",
            f"Delete group '{selected}'?\nAny servers in this group will be moved to 'General'.",
            parent=self,
        ):
            return
        try:
            self.db.delete_group(selected)
            self._refresh_list()
        except Exception as exc:
            messagebox.showerror("Cannot Delete Group", str(exc), parent=self)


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

        self.title("Settings")
        self.configure(bg=BG_SURFACE)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self._build_dialog()
        self._sync_fields()
        apply_dark_titlebar(self)
        self.bind("<Escape>", lambda _e: self.destroy())

        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(0, px)}+{max(0, py)}")

    def _build_dialog(self) -> None:
        body = tk.Frame(self, bg=BG_SURFACE, padx=22, pady=18)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(0, weight=1)

        tk.Label(
            body,
            text="Notifications & Alerts",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 12))

        tk.Checkbutton(
            body,
            text="Show OS desktop notification when batch finishes",
            variable=self.var_desktop,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 8))

        tk.Checkbutton(
            body,
            text="Notify only on failures or reboot required",
            variable=self.var_only_alert,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(0, 12))

        tk.Label(body, text="Webhook Provider", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL, anchor="w").grid(
            row=3, column=0, columnspan=2, sticky="ew", pady=(0, 4)
        )
        self.combo_type = ttk.Combobox(
            body,
            textvariable=self.var_webhook_type,
            values=list(WEBHOOK_TYPES),
            state="readonly",
            style="Modern.TCombobox",
            width=36,
        )
        self.combo_type.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        self.combo_type.bind("<<ComboboxSelected>>", lambda _e: self._sync_fields())

        self.lbl_url = tk.Label(
            body,
            text="Webhook URL (Discord/Slack) or Telegram Bot Token",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
            anchor="w",
        )
        self.lbl_url.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(0, 4))

        self.entry_url = make_entry(body, self.var_webhook_url, show="•", width=34)
        self.entry_url.grid(row=6, column=0, sticky="ew", ipady=4, padx=(0, 8), pady=(0, 10))

        self.chk_show_url = tk.Checkbutton(
            body,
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
            body,
            text="Telegram Chat ID",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
            anchor="w",
        )
        self.lbl_chat.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(0, 4))

        self.entry_chat = make_entry(body, self.var_chat_id, width=38)
        self.entry_chat.grid(row=8, column=0, columnspan=2, sticky="ew", ipady=4, pady=(0, 16))

        btn_bar = tk.Frame(body, bg=BG_SURFACE)
        btn_bar.grid(row=9, column=0, columnspan=2, sticky="ew", pady=(0, 14))

        make_button(btn_bar, "Send Test", self._on_test, variant="secondary", padx=12, pady=6).pack(
            side="left"
        )
        make_button(btn_bar, "Save", self._on_save, variant="primary", padx=16, pady=6).pack(
            side="right"
        )
        make_button(btn_bar, "Cancel", self.destroy, variant="secondary", padx=14, pady=6).pack(
            side="right", padx=(0, 8)
        )

        tk.Frame(body, bg=BORDER, height=1).grid(row=10, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        tk.Label(
            body,
            text="Maintenance Window (Auto/Headless Safety)",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=11, column=0, columnspan=2, sticky="ew", pady=(0, 6))

        tk.Checkbutton(
            body,
            text="Only allow automatic updates inside maintenance window",
            variable=self.var_maint_enabled,
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            selectcolor=BG_CANVAS,
            activebackground=BG_SURFACE,
            activeforeground=FG_PRIMARY,
            font=FONT_UI,
        ).grid(row=12, column=0, columnspan=2, sticky="w", pady=(0, 8))

        times_row = tk.Frame(body, bg=BG_SURFACE)
        times_row.grid(row=13, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        tk.Label(times_row, text="Start (HH:MM):", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        make_entry(times_row, self.var_maint_start, width=8).pack(side="left", ipady=3, padx=(0, 14))
        tk.Label(times_row, text="End (HH:MM):", bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL).pack(
            side="left", padx=(0, 6)
        )
        make_entry(times_row, self.var_maint_end, width=8).pack(side="left", ipady=3)

        days_row = tk.Frame(body, bg=BG_SURFACE)
        days_row.grid(row=14, column=0, columnspan=2, sticky="w", pady=(0, 14))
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

        tk.Frame(body, bg=BORDER, height=1).grid(row=15, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        tk.Label(
            body,
            text="Profile Backup & Restore (No Passwords)",
            bg=BG_SURFACE,
            fg=FG_PRIMARY,
            font=FONT_SECTION,
            anchor="w",
        ).grid(row=16, column=0, columnspan=2, sticky="ew", pady=(0, 8))

        backup_bar = tk.Frame(body, bg=BG_SURFACE)
        backup_bar.grid(row=17, column=0, columnspan=2, sticky="ew")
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

        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(0, px)}+{max(0, py)}")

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
