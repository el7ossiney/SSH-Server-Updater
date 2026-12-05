"""Shared helpers for desktop UI views."""

import sys
import tkinter as tk
from tkinter import ttk
from typing import Callable

from ssh_updater.ui.theme import (
    ACCENT_INFO,
    BG_SURFACE,
    FG_ERROR,
    FG_INFO,
    FG_MUTED,
    FG_PRIMARY,
    FG_SUCCESS,
    FG_WARNING,
    NAV_ACTIVE,
)


def configure_tree_tags(tree: ttk.Treeview) -> None:
    """Apply standard status color tags to a Treeview."""
    tree.tag_configure("pending", foreground=FG_MUTED)
    tree.tag_configure("running", foreground=FG_INFO)
    tree.tag_configure("uptodate", foreground=FG_SUCCESS)
    tree.tag_configure("upgraded", foreground="#34d399")
    tree.tag_configure("updates", foreground=FG_WARNING)
    tree.tag_configure("reboot", foreground=FG_WARNING, background="#451a03")
    tree.tag_configure("error", foreground=FG_ERROR, background="#450a0a")
    tree.tag_configure("cancelled", foreground="#fdba74")


def copy_text_widget(
    root: tk.Tk,
    widget: tk.Text,
    set_banner: Callable[[str, str, str, str], None],
) -> None:
    """Copy non-empty contents of a Text widget to the OS clipboard."""
    content = widget.get("1.0", tk.END).strip()
    if not content:
        return
    root.clipboard_clear()
    root.clipboard_append(content)
    set_banner("Copied output to clipboard.", BG_SURFACE, FG_INFO, ACCENT_INFO)


def attach_tree_context_menu(
    tree: ttk.Treeview,
    build_items: Callable[[str], list[tuple[str, Callable[[], None]] | None]],
) -> tk.Menu:
    """Attach a right-click context menu to a Treeview that targets the row under cursor."""
    menu = tk.Menu(
        tree,
        tearoff=0,
        bg=BG_SURFACE,
        fg=FG_PRIMARY,
        activebackground=NAV_ACTIVE,
        activeforeground=FG_PRIMARY,
        bd=0,
    )

    def on_popup(event: tk.Event) -> None:
        iid = tree.identify_row(event.y)
        if not iid:
            return
        if iid not in tree.selection():
            tree.selection_set(iid)
        tree.focus(iid)
        items = build_items(iid)
        if not items:
            return
        menu.delete(0, tk.END)
        for entry in items:
            if entry is None:
                menu.add_separator()
            else:
                label, callback = entry
                menu.add_command(label=label, command=callback)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    tree.bind("<Button-3>", on_popup)
    if sys.platform == "darwin":
        tree.bind("<Button-2>", on_popup)
    return menu
