"""Cross-platform OS terminal launcher for one-click interactive SSH sessions."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from typing import Any, Callable

_SAFE_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")


def validate_ssh_alias(alias: str) -> str:
    """Validate an SSH alias strictly before passing it to an OS terminal command."""
    clean = (alias or "").strip()
    if not clean or not _SAFE_ALIAS_RE.match(clean):
        raise ValueError(
            "Invalid SSH alias for terminal launch. Use letters, digits, '.', '_', ':', '@', or '-' only."
        )
    return clean


def build_terminal_command(
    alias: str,
    platform: str | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> list[str]:
    """Build an argv command list that opens a new OS terminal running `ssh -- <alias>`."""
    clean_alias = validate_ssh_alias(alias)
    target_platform = platform or sys.platform

    if target_platform == "win32":
        wt = which_fn("wt.exe") or which_fn("wt")
        if wt:
            return [wt, "new-tab", "ssh", "--", clean_alias]
        ps = which_fn("powershell.exe") or which_fn("powershell")
        if ps:
            return [ps, "-NoExit", "-Command", f"& ssh -- '{clean_alias}'"]
        return ["cmd.exe", "/k", "ssh", "--", clean_alias]

    if target_platform == "darwin":
        return [
            "osascript",
            "-e",
            "on run argv",
            "-e",
            'tell application "Terminal" to do script ("ssh -- " & quoted form of (item 1 of argv))',
            "-e",
            'tell application "Terminal" to activate',
            "-e",
            "end run",
            clean_alias,
        ]

    linux_candidates: tuple[tuple[str, list[str]], ...] = (
        ("x-terminal-emulator", ["-e", "ssh", "--", clean_alias]),
        ("gnome-terminal", ["--", "ssh", "--", clean_alias]),
        ("konsole", ["-e", "ssh", "--", clean_alias]),
        ("xfce4-terminal", ["-e", f"ssh -- {clean_alias}"]),
        ("kitty", ["ssh", "--", clean_alias]),
        ("alacritty", ["-e", "ssh", "--", clean_alias]),
        ("xterm", ["-e", "ssh", "--", clean_alias]),
    )
    for binary, args in linux_candidates:
        resolved = which_fn(binary)
        if resolved:
            return [resolved, *args]

    raise RuntimeError(
        "No supported terminal emulator found (tried x-terminal-emulator, gnome-terminal, konsole, xfce4-terminal, kitty, alacritty, xterm)."
    )


def open_ssh_terminal(
    alias: str,
    popen_factory: Callable[..., Any] = subprocess.Popen,
    platform: str | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> tuple[bool, str]:
    """Launch an interactive SSH terminal window for the given alias."""
    try:
        cmd = build_terminal_command(alias, platform=platform, which_fn=which_fn)
        popen_factory(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True, f"Opened SSH terminal for '{alias.strip()}'."
    except Exception as exc:
        return False, f"Could not open SSH terminal: {exc}"
