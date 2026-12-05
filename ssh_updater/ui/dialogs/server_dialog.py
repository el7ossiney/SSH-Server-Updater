"""Modal dialog for adding or editing a server stored in SQLite."""

from dataclasses import dataclass, field
import tkinter as tk
from tkinter import messagebox, ttk

from ssh_updater.domain.distros import (
    get_distro,
    get_distro_by_label,
    list_distro_labels,
    parse_exclude_packages,
)
from ssh_updater.domain.models import ServerTarget
from ssh_updater.infrastructure.ssl_checker import parse_tls_endpoints
from ssh_updater.ui.dialogs.common import DEFAULT_GROUPS, center_dialog, merge_groups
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
    tls_endpoints: list[str] = field(default_factory=list)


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

        self._group_choices = merge_groups(existing_groups)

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
        self.var_tls_endpoints = tk.StringVar(
            value=", ".join(existing.tls_endpoints) if (existing and existing.tls_endpoints) else ""
        )
        self.var_enabled = tk.BooleanVar(value=existing.enabled if existing else True)
        self.var_notes = tk.StringVar(value=existing.notes if existing else "")

        self._build_dialog()
        apply_dark_titlebar(self)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.bind("<Return>", lambda _e: self._on_submit())

        center_dialog(self, parent)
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

        text_fields = [
            ("Notes (optional)", self.var_notes, "entry_notes"),
            ("Pre-Update Hook (optional, e.g. backup or maintenance mode)", self.var_pre_update_cmd, "entry_pre_update"),
            ("Post-Update Health Check (optional, e.g. systemctl is-active nginx)", self.var_health_cmd, "entry_health"),
        ]
        for label_text, var, attr_name in text_fields:
            tk.Label(body, text=label_text, bg=BG_SURFACE, fg=FG_MUTED, font=FONT_SMALL, anchor="w").grid(
                row=next_row, column=0, columnspan=2, sticky="ew", pady=(2, 4)
            )
            next_row += 1
            entry = make_entry(body, var, width=38)
            entry.grid(row=next_row, column=0, columnspan=2, sticky="ew", ipady=4, pady=(0, 8))
            setattr(self, attr_name, entry)
            next_row += 1

        row_extra = tk.Frame(body, bg=BG_SURFACE)
        row_extra.grid(row=next_row, column=0, columnspan=2, sticky="ew", pady=(2, 10))
        row_extra.grid_columnconfigure(0, weight=1)
        row_extra.grid_columnconfigure(1, weight=1)

        tk.Label(
            row_extra,
            text="Exclude Packages (comma-separated)",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", padx=(0, 8), pady=(0, 4))
        tk.Label(
            row_extra,
            text="TLS Endpoints for SSL Monitor (host[:port])",
            bg=BG_SURFACE,
            fg=FG_MUTED,
            font=FONT_SMALL,
            anchor="w",
        ).grid(row=0, column=1, sticky="ew", pady=(0, 4))

        self.entry_exclude_pkgs = make_entry(row_extra, self.var_exclude_pkgs, width=20)
        self.entry_exclude_pkgs.grid(row=1, column=0, sticky="ew", ipady=4, padx=(0, 8))

        self.entry_tls_endpoints = make_entry(row_extra, self.var_tls_endpoints, width=20)
        self.entry_tls_endpoints.grid(row=1, column=1, sticky="ew", ipady=4)
        next_row += 1

        checkboxes = [
            ("Security updates only (where supported)", self.var_security_only, 4),
            ("Auto-remove unused packages after upgrade (autoremove)", self.var_autoremove, 4),
            ("Enabled (include in Run All / Group & scheduled runs)", self.var_enabled, 16),
        ]
        for label_text, var, pad_bottom in checkboxes:
            tk.Checkbutton(
                body,
                text=label_text,
                variable=var,
                bg=BG_SURFACE,
                fg=FG_PRIMARY,
                selectcolor=BG_CANVAS,
                activebackground=BG_SURFACE,
                activeforeground=FG_PRIMARY,
                font=FONT_UI,
            ).grid(row=next_row, column=0, columnspan=2, sticky="w", pady=(0, pad_bottom))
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
            tls_endpoints = parse_tls_endpoints(self.var_tls_endpoints.get())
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
            tls_endpoints=tls_endpoints,
        )
        self.destroy()
