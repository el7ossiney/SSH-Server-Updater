"""Shared helpers for desktop UI views."""

import tkinter as tk
from tkinter import ttk
from typing import Callable

from ssh_updater.ui.theme import (
    ACCENT_INFO,
    BG_SURFACE,
    FG_ERROR,
    FG_INFO,
    FG_MUTED,
    FG_SUCCESS,
    FG_WARNING,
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
