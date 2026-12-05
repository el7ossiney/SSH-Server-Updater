"""Modal dialog for creating, renaming, and deleting server groups."""

import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.ui.dialogs.common import center_dialog
from ssh_updater.ui.theme import (
    BG_SURFACE,
    BG_TERMINAL,
    BORDER,
    FG_PRIMARY,
    FONT_SECTION,
    FONT_UI,
    apply_dark_titlebar,
    make_button,
    make_entry,
)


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

        center_dialog(self, parent)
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
