"""Live background release checker and in-app self-update controller."""

from pathlib import Path
import queue
import sys
import threading
import tkinter as tk
from tkinter import messagebox
from typing import Callable
import webbrowser

from ssh_updater import APP_VERSION, resolve_data_dir
from ssh_updater.infrastructure.update_checker import (
    ReleaseInfo,
    check_latest_release_info,
    download_and_verify_release,
    launch_windows_installer,
)
from ssh_updater.ui.theme import (
    ACCENT_ERROR,
    ACCENT_INFO,
    ACCENT_SUCCESS,
    BG_ERROR,
    BG_INFO,
    BG_SUCCESS,
    FG_ERROR,
    FG_INFO,
    FG_SUCCESS,
    FONT_UI_BOLD,
    make_button,
)

UPDATE_POLL_INTERVAL_MS = 90_000


class UpdateController:
    """Polls GitHub Releases periodically (ETag-cached) and drives top bar & badge updates."""

    def __init__(
        self,
        root: tk.Tk,
        ui_queue: queue.Queue,
        lbl_update_badge: tk.Label,
        set_banner: Callable[[str, str, str, str], None],
        on_close_app: Callable[[], None],
        check_updates: bool = False,
        app_version: str = APP_VERSION,
    ) -> None:
        self.root = root
        self.ui_queue = ui_queue
        self.lbl_update_badge = lbl_update_badge
        self._set_banner = set_banner
        self._on_close_app = on_close_app
        self._enabled = check_updates
        self._app_version = app_version

        self.available_release: ReleaseInfo | None = None
        self.is_downloading_update = False
        self._check_in_flight = False
        self._after_id: str | None = None
        self._etag_cache: dict[str, str] = {}
        self._notified_tag = ""

        self.update_bar: tk.Frame | None = None
        self.lbl_update_bar: tk.Label | None = None
        self.btn_update_now: tk.Button | None = None

        self.lbl_update_badge.bind("<Button-1>", lambda _e: self.on_update_click())

    def build_bar(self, parent: tk.Widget) -> tk.Frame:
        """Build the initially-hidden top update notification banner at row 0."""
        bar = tk.Frame(
            parent,
            bg=BG_SUCCESS,
            highlightthickness=1,
            highlightbackground=ACCENT_SUCCESS,
        )
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        bar.grid_columnconfigure(1, weight=1)

        tk.Frame(bar, bg=ACCENT_SUCCESS, width=4).grid(row=0, column=0, sticky="ns")

        lbl = tk.Label(
            bar,
            text="",
            bg=BG_SUCCESS,
            fg=FG_SUCCESS,
            font=FONT_UI_BOLD,
            anchor="w",
            padx=14,
            pady=8,
        )
        lbl.grid(row=0, column=1, sticky="ew")

        actions = tk.Frame(bar, bg=BG_SUCCESS, padx=10, pady=6)
        actions.grid(row=0, column=2, sticky="e")

        btn_now = make_button(
            actions,
            "Update Now",
            self.on_update_click,
            variant="primary",
            padx=12,
            pady=4,
        )
        btn_now.pack(side="left", padx=(0, 6))

        make_button(
            actions,
            "Dismiss",
            self.dismiss_bar,
            variant="ghost",
            padx=10,
            pady=4,
        ).pack(side="left")

        bar.grid_remove()
        self.update_bar = bar
        self.lbl_update_bar = lbl
        self.btn_update_now = btn_now
        return bar

    def start(self) -> None:
        """Run an initial check immediately and schedule periodic background polling."""
        if not self._enabled:
            return
        self.check_now()
        self._schedule_next()

    def stop(self) -> None:
        """Cancel any pending periodic update timer."""
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def check_now(self) -> None:
        """Trigger a non-blocking background GitHub Release check unless one is in flight."""
        if self._check_in_flight or self.is_downloading_update:
            return
        self._check_in_flight = True

        def worker() -> None:
            try:
                info = check_latest_release_info(self._app_version, etag_cache=self._etag_cache)
                if info is not None:
                    self.ui_queue.put(("update_available", info))
            finally:
                self._check_in_flight = False

        threading.Thread(target=worker, daemon=True).start()

    def _schedule_next(self) -> None:
        if not self._enabled:
            return
        self.stop()
        self._after_id = self.root.after(UPDATE_POLL_INTERVAL_MS, self._on_periodic_check)

    def _on_periodic_check(self) -> None:
        self._after_id = None
        self.check_now()
        self._schedule_next()

    def dismiss_bar(self) -> None:
        """Hide the top update bar for the currently announced release tag."""
        if self.update_bar is not None:
            self.update_bar.grid_remove()

    def handle_update_available(self, info: ReleaseInfo) -> None:
        """Surface a newly discovered release immediately in sidebar badge and top bar."""
        self.available_release = info
        self.lbl_update_badge.configure(text=f"Update {info.tag}")
        if not self.lbl_update_badge.winfo_ismapped():
            self.lbl_update_badge.pack(side="left", padx=(6, 0))

        if info.tag != self._notified_tag:
            self._notified_tag = info.tag
            if self.lbl_update_bar is not None:
                self.lbl_update_bar.configure(
                    text=(
                        f"New update available: {info.tag} (current v{self._app_version}) "
                        "— click Update Now to install safely."
                    )
                )
            if self.update_bar is not None:
                self.update_bar.grid()

    def on_update_click(self) -> None:
        """Confirm and download + SHA-256 verify + install the available release."""
        release = self.available_release
        if release is None or self.is_downloading_update:
            return
        if not release.asset_url or not release.checksums_url:
            webbrowser.open(release.html_url)
            return

        action_note = (
            "and launch the installer automatically"
            if sys.platform == "win32"
            else "into your local updates folder"
        )
        choice = messagebox.askyesnocancel(
            f"Update Available ({release.tag})",
            f"A new version ({release.tag}) is available.\n\n"
            f"Click 'Yes' to download '{release.asset_name}', verify its SHA-256 checksum, {action_note}.\n"
            f"Click 'No' to open the release page in your browser instead.",
            parent=self.root,
        )
        if choice is None:
            return
        if not choice:
            webbrowser.open(release.html_url)
            return

        self.is_downloading_update = True
        self.lbl_update_badge.configure(text="Downloading...")
        if self.btn_update_now is not None:
            self.btn_update_now.configure(state="disabled", text="Downloading...")
        self._set_banner(
            f"Downloading {release.asset_name} ({release.tag})...",
            BG_INFO,
            FG_INFO,
            ACCENT_INFO,
        )

        def download_worker() -> None:
            def on_prog(done: int, total: int) -> None:
                self.ui_queue.put(("self_update_progress", done, total))

            try:
                verified_path = download_and_verify_release(
                    release,
                    resolve_data_dir() / "updates",
                    on_progress=on_prog,
                )
                self.ui_queue.put(("self_update_done", verified_path))
            except Exception as exc:
                self.ui_queue.put(("self_update_error", str(exc)))

        threading.Thread(target=download_worker, daemon=True).start()

    def handle_progress(self, done_bytes: int, total_bytes: int) -> None:
        """Reflect download progress on both the sidebar badge and Update Now button."""
        if total_bytes <= 0:
            return
        pct = min(100, int(done_bytes * 100 / total_bytes))
        self.lbl_update_badge.configure(text=f"Updating {pct}%")
        if self.btn_update_now is not None:
            self.btn_update_now.configure(text=f"Updating {pct}%")

    def _restore_controls_after_download(self) -> None:
        self.is_downloading_update = False
        if self.available_release:
            self.lbl_update_badge.configure(text=f"Update {self.available_release.tag}")
        if self.btn_update_now is not None:
            self.btn_update_now.configure(state="normal", text="Update Now")

    def handle_done(self, verified_path: Path) -> bool:
        """Handle verified release artifact; returns True if the app closed to launch installer."""
        self._restore_controls_after_download()
        if sys.platform == "win32":
            self._set_banner(
                f"Verified SHA-256! Launching {verified_path.name}...",
                BG_SUCCESS,
                FG_SUCCESS,
                ACCENT_SUCCESS,
            )
            try:
                launch_windows_installer(verified_path)
                self._on_close_app()
                return True
            except Exception as exc:
                messagebox.showerror("Installer Launch Failed", str(exc), parent=self.root)
                return False

        self._set_banner(
            f"Verified update saved: {verified_path}",
            BG_SUCCESS,
            FG_SUCCESS,
            ACCENT_SUCCESS,
        )
        messagebox.showinfo(
            "Verified Update Ready",
            f"Downloaded and verified SHA-256:\n{verified_path}",
            parent=self.root,
        )
        return False

    def handle_error(self, err_msg: str) -> None:
        """Show fail-closed verification/download error and restore controls."""
        self._restore_controls_after_download()
        self._set_banner(f"Update verification failed: {err_msg}", BG_ERROR, FG_ERROR, ACCENT_ERROR)
        messagebox.showerror("Update Failed", err_msg, parent=self.root)
