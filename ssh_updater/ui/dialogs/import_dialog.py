"""Modal dialog for importing SSH aliases discovered in ~/.ssh/config."""

import tkinter as tk
from tkinter import messagebox, ttk

from ssh_updater.domain.distros import get_distro, get_distro_by_label, list_distro_labels
from ssh_updater.infrastructure.ssh_config_parser import SshConfigHost
from ssh_updater.ui.dialogs.common import center_dialog, merge_groups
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

        self._group_choices = merge_groups(existing_groups)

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
        center_dialog(self, parent, width=560, height=530)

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
