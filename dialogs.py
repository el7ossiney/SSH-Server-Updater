"""Modern modal dialogs for adding/editing servers and importing ~/.ssh/config."""

import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from db_store import DatabaseStore
from distros import get_distro, get_distro_by_label, list_distro_labels
from models import ServerTarget
from ssh_config_parser import SshConfigHost
from theme import (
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
        self.result: tuple[str, str | None, bool, str, str, str, bool] | None = None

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
            text="Enabled (include in auto-loop on startup)",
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

        group_name = self.var_group.get().strip() or "General"
        distro_key = get_distro_by_label(self.var_distro.get()).key
        self.result = (
            alias,
            pw_value,
            bool(self.var_enabled.get()),
            self.var_notes.get().strip(),
            distro_key,
            group_name,
            bool(self.var_autoremove.get()),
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
