"""Single entry point for GUI and headless CLI modes."""

from __future__ import annotations

import sys

from ssh_updater.application.cli import run_cli
from ssh_updater.ui.app import create_app

if __name__ == "__main__":
    if "--headless" in sys.argv[1:]:
        raise SystemExit(run_cli(sys.argv[1:]))
    app_root = create_app(auto_start=False, check_updates=True)
    app_root.mainloop()
