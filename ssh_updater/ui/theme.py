"""Modern dark UI theme, Windows dark titlebar helper, and widget factories."""

import ctypes
import tkinter as tk
from tkinter import ttk


BG_CANVAS = "#0b1120"
BG_RAIL = "#0f172a"
BG_SURFACE = "#111827"
BG_SURFACE_ALT = "#162032"
BG_TERMINAL = "#070b14"

BORDER = "#1f2937"
BORDER_LIGHT = "#334155"

ACCENT = "#3b82f6"
ACCENT_HOVER = "#2563eb"
SECONDARY = "#1e293b"
SECONDARY_HOVER = "#334155"
DANGER = "#dc2626"
DANGER_HOVER = "#b91c1c"
NAV_ACTIVE = "#1e293b"
NAV_HOVER = "#172033"

FG_PRIMARY = "#f8fafc"
FG_SECONDARY = "#cbd5e1"
FG_MUTED = "#94a3b8"
FG_DISABLED = "#475569"

FG_SUCCESS = "#34d399"
BG_SUCCESS = "#064e3b"
ACCENT_SUCCESS = "#10b981"

FG_WARNING = "#fbbf24"
BG_WARNING = "#451a03"
ACCENT_WARNING = "#f59e0b"

FG_ERROR = "#fca5a5"
BG_ERROR = "#450a0a"
ACCENT_ERROR = "#ef4444"

FG_INFO = "#93c5fd"
BG_INFO = "#172554"
ACCENT_INFO = "#3b82f6"

FONT_UI = ("Segoe UI", 10)
FONT_UI_BOLD = ("Segoe UI", 10, "bold")
FONT_SMALL = ("Segoe UI", 9)
FONT_SMALL_BOLD = ("Segoe UI", 9, "bold")
FONT_TITLE = ("Segoe UI", 14, "bold")
FONT_SECTION = ("Segoe UI", 11, "bold")
FONT_KPI = ("Segoe UI", 18, "bold")
FONT_MONO = ("Consolas", 10)


def enable_dpi_awareness() -> None:
    """Enable crisp High-DPI rendering on Windows."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def apply_dark_titlebar(window: tk.Misc) -> None:
    """Apply Windows 10/11 immersive dark mode title bar when supported."""
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        if not hwnd:
            hwnd = window.winfo_id()
        value = ctypes.c_int(1)
        for attr in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd,
                attr,
                ctypes.byref(value),
                ctypes.sizeof(value),
            )
    except Exception:
        pass


def configure_ttk_styles(root: tk.Tk) -> None:
    """Configure modern dark ttk styles for Treeview, Combobox, and Scrollbar."""
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass

    style.configure(
        "Modern.Treeview",
        background=BG_TERMINAL,
        fieldbackground=BG_TERMINAL,
        foreground=FG_SECONDARY,
        bordercolor=BORDER,
        lightcolor=BG_TERMINAL,
        darkcolor=BG_TERMINAL,
        borderwidth=0,
        rowheight=34,
        font=FONT_UI,
    )
    style.configure(
        "Modern.Treeview.Heading",
        background=BG_SURFACE_ALT,
        foreground=FG_PRIMARY,
        bordercolor=BORDER,
        relief="flat",
        padding=(10, 7),
        font=FONT_SMALL_BOLD,
    )
    style.map(
        "Modern.Treeview.Heading",
        background=[("active", SECONDARY_HOVER)],
    )
    style.map(
        "Modern.Treeview",
        background=[("selected", "#1d4ed8")],
        foreground=[("selected", FG_PRIMARY)],
    )

    style.configure(
        "Modern.TCombobox",
        fieldbackground=BG_SURFACE_ALT,
        background=SECONDARY,
        foreground=FG_PRIMARY,
        arrowcolor=FG_MUTED,
        bordercolor=BORDER_LIGHT,
        darkcolor=BG_SURFACE_ALT,
        lightcolor=BG_SURFACE_ALT,
        insertcolor=FG_PRIMARY,
        padding=(8, 5),
        font=FONT_UI,
    )
    style.map(
        "Modern.TCombobox",
        fieldbackground=[("readonly", BG_SURFACE_ALT), ("disabled", BG_CANVAS)],
        foreground=[("readonly", FG_PRIMARY), ("disabled", FG_DISABLED)],
        selectbackground=[("readonly", BG_SURFACE_ALT)],
        selectforeground=[("readonly", FG_PRIMARY)],
        background=[("active", SECONDARY_HOVER)],
    )
    root.option_add("*TCombobox*Listbox.background", BG_SURFACE)
    root.option_add("*TCombobox*Listbox.foreground", FG_PRIMARY)
    root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
    root.option_add("*TCombobox*Listbox.selectForeground", FG_PRIMARY)

    style.configure(
        "Vertical.TScrollbar",
        background=SECONDARY,
        troughcolor=BG_TERMINAL,
        bordercolor=BG_TERMINAL,
        arrowcolor=FG_MUTED,
        relief="flat",
        width=10,
    )

    style.configure(
        "Modern.TNotebook",
        background=BG_SURFACE,
        borderwidth=0,
        tabmargins=(0, 0, 0, 0),
    )
    style.configure(
        "Modern.TNotebook.Tab",
        background=BG_CANVAS,
        foreground=FG_MUTED,
        padding=(14, 7),
        borderwidth=0,
        font=FONT_SMALL_BOLD,
    )
    style.map(
        "Modern.TNotebook.Tab",
        background=[("selected", BG_SURFACE_ALT), ("active", SECONDARY_HOVER)],
        foreground=[("selected", FG_PRIMARY), ("active", FG_PRIMARY)],
    )
    style.map(
        "Vertical.TScrollbar",
        background=[("active", SECONDARY_HOVER)],
    )


def make_card(parent: tk.Widget, padx: int = 14, pady: int = 12, bg: str = BG_SURFACE) -> tk.Frame:
    """Create a bordered surface card frame."""
    return tk.Frame(
        parent,
        bg=bg,
        padx=padx,
        pady=pady,
        highlightthickness=1,
        highlightbackground=BORDER,
    )


def make_entry(
    parent: tk.Widget,
    textvariable: tk.StringVar,
    show: str = "",
    width: int = 34,
) -> tk.Entry:
    """Create a flat dark-themed text entry with focus border."""
    return tk.Entry(
        parent,
        textvariable=textvariable,
        show=show,
        width=width,
        bg=BG_CANVAS,
        fg=FG_PRIMARY,
        insertbackground=FG_PRIMARY,
        disabledbackground=BG_SURFACE_ALT,
        disabledforeground=FG_MUTED,
        relief="flat",
        highlightthickness=1,
        highlightbackground=BORDER_LIGHT,
        highlightcolor=ACCENT,
        font=FONT_UI,
    )


def make_button(
    parent: tk.Widget,
    text: str,
    command,
    variant: str = "secondary",
    padx: int = 13,
    pady: int = 6,
    anchor: str = "center",
    width: int | None = None,
) -> tk.Button:
    """Create a modern flat button with hover feedback."""
    palettes = {
        "primary": (ACCENT, ACCENT_HOVER, FG_PRIMARY, FONT_UI_BOLD),
        "secondary": (SECONDARY, SECONDARY_HOVER, FG_PRIMARY, FONT_UI),
        "danger": (DANGER, DANGER_HOVER, FG_PRIMARY, FONT_UI_BOLD),
        "ghost": (BG_SURFACE, SECONDARY, FG_SECONDARY, FONT_SMALL),
        "nav": (BG_RAIL, NAV_HOVER, FG_SECONDARY, FONT_UI_BOLD),
    }
    bg, hover_bg, fg, font = palettes.get(variant, palettes["secondary"])

    kwargs: dict = {
        "text": text,
        "command": command,
        "bg": bg,
        "fg": fg,
        "activebackground": hover_bg,
        "activeforeground": FG_PRIMARY,
        "disabledforeground": FG_DISABLED,
        "relief": "flat",
        "bd": 0,
        "padx": padx,
        "pady": pady,
        "anchor": anchor,
        "cursor": "hand2",
        "font": font,
    }
    if width is not None:
        kwargs["width"] = width

    btn = tk.Button(parent, **kwargs)
    btn._base_bg = bg  # type: ignore[attr-defined]
    btn._hover_bg = hover_bg  # type: ignore[attr-defined]

    def on_enter(_e) -> None:
        if str(btn["state"]) != "disabled":
            btn.configure(bg=btn._hover_bg)  # type: ignore[attr-defined]

    def on_leave(_e) -> None:
        if str(btn["state"]) != "disabled":
            btn.configure(bg=btn._base_bg)  # type: ignore[attr-defined]

    btn.bind("<Enter>", on_enter)
    btn.bind("<Leave>", on_leave)
    return btn
