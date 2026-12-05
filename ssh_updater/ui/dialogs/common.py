"""Shared dialog layout helpers and default group presets."""

import tkinter as tk

DEFAULT_GROUPS = ("General", "Production", "Staging", "HomeLab")


def merge_groups(existing_groups: list[str] | None) -> list[str]:
    """Return default groups merged with any user-defined groups without duplicates."""
    groups: list[str] = list(DEFAULT_GROUPS)
    for group_name in existing_groups or []:
        if group_name and group_name not in groups:
            groups.append(group_name)
    return groups


def center_dialog(dialog: tk.Toplevel, parent: tk.Tk, width: int | None = None, height: int | None = None) -> None:
    """Center a modal Toplevel dialog over its parent window."""
    dialog.update_idletasks()
    dlg_w = width if width is not None else dialog.winfo_width()
    dlg_h = height if height is not None else dialog.winfo_height()
    px = parent.winfo_rootx() + (parent.winfo_width() - dlg_w) // 2
    py = parent.winfo_rooty() + (parent.winfo_height() - dlg_h) // 2
    if width is not None and height is not None:
        dialog.geometry(f"{width}x{height}+{max(0, px)}+{max(0, py)}")
    else:
        dialog.geometry(f"+{max(0, px)}+{max(0, py)}")
