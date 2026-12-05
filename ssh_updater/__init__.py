"""SSH Server Updater package."""

from __future__ import annotations

import os
from pathlib import Path
import sys

APP_VERSION = "3.0.0"


def resolve_app_dir() -> Path:
    """Resolve the application root directory (bundled executable folder or workspace root)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resolve_data_dir() -> Path:
    """Resolve the writable user data directory for updater.db and runtime config."""
    override = os.environ.get("SSH_UPDATER_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser()

    if getattr(sys, "frozen", False):
        if sys.platform == "win32":
            base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
            return base / "SSH-Server-Updater"
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / "SSH-Server-Updater"
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
        return base / "ssh-server-updater"

    return Path(__file__).resolve().parent.parent


def resource_path(relative_path: str) -> Path:
    """Resolve bundled or workspace resource paths (e.g., assets/app.ico)."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / relative_path
