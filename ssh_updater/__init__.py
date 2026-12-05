"""SSH Server Updater package."""

from __future__ import annotations

import sys
from pathlib import Path

APP_VERSION = "2.0.0"


def resolve_app_dir() -> Path:
    """Resolve the application root directory for runtime data files."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resource_path(relative_path: str) -> Path:
    """Resolve bundled or workspace resource paths (e.g., assets/app.ico)."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / relative_path
