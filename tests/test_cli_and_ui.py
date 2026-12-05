"""Unit tests for headless CLI, maintenance window guard, and desktop UI controllers."""

from contextlib import redirect_stdout
from datetime import datetime
import io
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_helpers import FakePopenProcess, install_ci_secret_mocks, uninstall_ci_secret_mocks  # noqa: E402

from ssh_updater import APP_VERSION  # noqa: E402
from ssh_updater.application.cli import run_cli  # noqa: E402
from ssh_updater.domain.maintenance import (  # noqa: E402
    MaintenanceWindow,
    is_within_window,
    load_maintenance_window,
    save_maintenance_window,
)
from ssh_updater.infrastructure.db_store import DatabaseStore  # noqa: E402
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner  # noqa: E402
from ssh_updater.infrastructure.update_checker import ReleaseInfo  # noqa: E402
from ssh_updater.ui.app import _format_fleet_preview, create_app  # noqa: E402
from ssh_updater.ui.update_controller import UPDATE_POLL_INTERVAL_MS, UpdateController  # noqa: E402

_HEADLESS_LINUX = (
    sys.platform.startswith("linux")
    and not os.environ.get("DISPLAY")
    and not os.environ.get("WAYLAND_DISPLAY")
)


def setUpModule() -> None:
    install_ci_secret_mocks()


def tearDownModule() -> None:
    uninstall_ci_secret_mocks()


class TestCliAndMaintenance(unittest.TestCase):
    def test_headless_cli_exit_codes_and_logging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cli.db"
            store = DatabaseStore(db_path)

            self.assertEqual(run_cli(["--headless", "--db", str(db_path)]), 2)

            store.add_server("web1", "pw", group_name="Prod", enabled=True)
            store.add_server("db1", "pw", group_name="Staging", enabled=True)

            proc_ok = FakePopenProcess(
                lines=[b"__UPDATES_COUNT__:0\n", b"__NO_UPDATES__\n", b"__NO_REBOOT__\n"],
                exit_code=0,
            )
            runner_ok = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_ok)
            code_ok = run_cli(
                ["--headless", "--db", str(db_path), "--group", "Prod", "--check-only"],
                runner=runner_ok,
            )
            self.assertEqual(code_ok, 0)
            logs = store.list_recent_logs(alias="web1")
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0].status, "up_to_date")

            proc_fail = FakePopenProcess(
                lines=[b"ssh: connect to host db1: Connection refused\n"],
                exit_code=255,
            )
            runner_fail = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_fail)
            code_fail = run_cli(
                ["--headless", "--db", str(db_path), "--alias", "db1", "--security-only"],
                runner=runner_fail,
            )
            self.assertEqual(code_fail, 1)

    def test_cli_v21_json_and_profile_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "cli_v21.db"
            db = DatabaseStore(db_path)
            db.add_server("web1", "pw", group_name="Prod")

            proc = FakePopenProcess(
                lines=[
                    b"__UPDATES_COUNT__:1\n",
                    b"Inst nginx [1.24] (1.26 Ubuntu)\n",
                    b"__CHECK_ONLY__\n",
                    b"__NO_REBOOT__\n",
                ],
                exit_code=0,
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = run_cli(
                    ["--headless", "--db", str(db_path), "--check-only", "--json"],
                    runner=SshAliasRunner(popen_factory=lambda *_a, **_kw: proc),
                )
            self.assertEqual(code, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["version"], APP_VERSION)
            self.assertEqual(data["summary"]["with_updates"], 1)
            self.assertEqual(data["results"][0]["packages"], ["Inst nginx [1.24] (1.26 Ubuntu)"])

            out_json = tmp_dir / "cli_profile.json"
            buf_exp = io.StringIO()
            with redirect_stdout(buf_exp):
                code_exp = run_cli(["--headless", "--db", str(db_path), "--export-profile", str(out_json), "--json"])
            self.assertEqual(code_exp, 0)
            self.assertEqual(json.loads(buf_exp.getvalue())["exported_servers"], 1)

    def test_maintenance_window_logic_and_cli_enforcement(self) -> None:
        with self.assertRaises(ValueError):
            is_within_window(MaintenanceWindow(enabled=True, start_hhmm="02:00", end_hhmm="02:00"))
        with self.assertRaises(ValueError):
            is_within_window(MaintenanceWindow(enabled=True, days=()))

        win_day = MaintenanceWindow(enabled=True, start_hhmm="02:00", end_hhmm="05:00", days=("SUN",))
        sun_0300 = datetime(2026, 12, 6, 3, 0)
        sun_0600 = datetime(2026, 12, 6, 6, 0)
        mon_0300 = datetime(2026, 12, 7, 3, 0)
        self.assertTrue(is_within_window(win_day, now=sun_0300)[0])
        self.assertFalse(is_within_window(win_day, now=sun_0600)[0])
        self.assertFalse(is_within_window(win_day, now=mon_0300)[0])

        win_night = MaintenanceWindow(enabled=True, start_hhmm="22:00", end_hhmm="04:00", days=("SAT",))
        sat_2300 = datetime(2026, 12, 5, 23, 0)
        sun_0200 = datetime(2026, 12, 6, 2, 0)
        sun_2300 = datetime(2026, 12, 6, 23, 0)
        self.assertTrue(is_within_window(win_night, now=sat_2300)[0])
        self.assertTrue(is_within_window(win_night, now=sun_0200)[0])
        self.assertFalse(is_within_window(win_night, now=sun_2300)[0])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "maint.db"
            db = DatabaseStore(db_path)
            db.add_server("web1", "pw", enabled=True)
            save_maintenance_window(
                db,
                MaintenanceWindow(enabled=True, start_hhmm="03:00", end_hhmm="03:05", days=("TUE",)),
            )
            loaded = load_maintenance_window(db)
            self.assertTrue(loaded.enabled)
            self.assertEqual(loaded.days, ("TUE",))

            with patch("ssh_updater.application.cli.is_within_window", return_value=(False, "Outside window")):
                buf_skip = io.StringIO()
                with redirect_stdout(buf_skip):
                    code_skip = run_cli(["--headless", "--db", str(db_path), "--json"])
                self.assertEqual(code_skip, 3)
                self.assertTrue(json.loads(buf_skip.getvalue())["skipped_maintenance"])

            proc_ok = FakePopenProcess(
                lines=[b"__UPDATES_COUNT__:0\n", b"__NO_UPDATES__\n", b"__NO_REBOOT__\n"],
                exit_code=0,
            )
            html_out = tmp_dir / "cli_report.html"
            with patch("ssh_updater.application.cli.is_within_window", return_value=(False, "Outside window")):
                code_override = run_cli(
                    ["--headless", "--db", str(db_path), "--ignore-maintenance", "--html-report", str(html_out)],
                    runner=SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_ok),
                )
            self.assertEqual(code_override, 0)
            self.assertTrue(html_out.exists())

    def test_health_check_cli_json_notify_and_bypasses_maintenance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health_cli.db"
            db = DatabaseStore(db_path)
            db.add_server("web1", "pw", enabled=True)
            save_maintenance_window(
                db,
                MaintenanceWindow(enabled=True, start_hhmm="03:00", end_hhmm="03:05", days=("TUE",)),
            )

            proc_healthy = FakePopenProcess(
                lines=[
                    b"__HEALTH_OS__:Ubuntu 24.04\n",
                    b"__HEALTH_KERNEL__:6.8.0\n",
                    b"__HEALTH_UPTIME__:up 2 days\n",
                    b"__HEALTH_DISK_PCT__:42\n",
                    b"__HEALTH_DISK_FREE__:28000MB\n",
                    b"__HEALTH_MEM_PCT__:55\n",
                    b"__HEALTH_MEM_SUM__:2200/4000MB\n",
                    b"__HEALTH_LOAD__:0.10 0.20 0.15\n",
                ],
                exit_code=0,
            )
            buf_ok = io.StringIO()
            with patch("ssh_updater.application.cli.is_within_window", return_value=(False, "Outside window")), \
                 redirect_stdout(buf_ok):
                code_ok = run_cli(
                    ["--headless", "--health-check", "--db", str(db_path), "--json"],
                    runner=SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_healthy),
                )
            self.assertEqual(code_ok, 0)
            data_ok = json.loads(buf_ok.getvalue())
            self.assertEqual(data_ok["mode"], "health_check")
            self.assertEqual(data_ok["summary"]["online"], 1)
            self.assertEqual(data_ok["summary"]["alerts"], 0)

            proc_warn = FakePopenProcess(
                lines=[
                    b"__HEALTH_OS__:Ubuntu 24.04\n",
                    b"__HEALTH_DISK_PCT__:88\n",
                    b"__HEALTH_DISK_FREE__:3000MB\n",
                    b"__HEALTH_MEM_PCT__:60\n",
                    b"__HEALTH_MEM_SUM__:2400/4000MB\n",
                ],
                exit_code=0,
            )
            buf_warn = io.StringIO()
            with patch("ssh_updater.application.cli.notify_health_summary") as mock_notify, \
                 redirect_stdout(buf_warn):
                code_warn = run_cli(
                    ["--headless", "--health-check", "--db", str(db_path), "--notify", "--json"],
                    runner=SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_warn),
                )
            self.assertEqual(code_warn, 1)
            self.assertEqual(mock_notify.call_count, 1)
            data_warn = json.loads(buf_warn.getvalue())
            self.assertEqual(data_warn["summary"]["warning"], 1)
            self.assertEqual(data_warn["summary"]["alerts"], 1)

    def test_security_audit_cli_json_and_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "audit_cli.db"
            db = DatabaseStore(db_path)
            db.add_server("web1", "pw", enabled=True)

            proc_high = FakePopenProcess(
                lines=[
                    b"__AUDIT_FW__:inactive\n",
                    b"__AUDIT_PORTS__:22,80\n",
                    b"__AUDIT_SSHD_ROOT__:yes\n",
                    b"__AUDIT_SSHD_PASS__:no\n",
                    b"__AUDIT_F2B__:active\n",
                    b"__AUDIT_FAILED_LOGINS__:0\n",
                ],
                exit_code=0,
            )
            buf_high = io.StringIO()
            with redirect_stdout(buf_high):
                code_high = run_cli(
                    ["--headless", "--security-audit", "--db", str(db_path), "--json"],
                    runner=SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_high),
                )
            self.assertEqual(code_high, 1)
            data_high = json.loads(buf_high.getvalue())
            self.assertEqual(data_high["mode"], "security_audit")
            self.assertEqual(data_high["summary"]["high"], 1)

            proc_low = FakePopenProcess(
                lines=[
                    b"__AUDIT_FW__:active\n",
                    b"__AUDIT_PORTS__:22\n",
                    b"__AUDIT_SSHD_ROOT__:no\n",
                    b"__AUDIT_SSHD_PASS__:no\n",
                    b"__AUDIT_F2B__:active\n",
                    b"__AUDIT_FAILED_LOGINS__:0\n",
                ],
                exit_code=0,
            )
            buf_low = io.StringIO()
            with redirect_stdout(buf_low):
                code_low = run_cli(
                    ["--headless", "--security-audit", "--db", str(db_path), "--json"],
                    runner=SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_low),
                )
            self.assertEqual(code_low, 0)
            self.assertEqual(json.loads(buf_low.getvalue())["summary"]["low"], 1)


class TestDesktopUI(unittest.TestCase):
    def test_fleet_preview_skips_table_headers(self) -> None:
        df_two = "Filesystem      Size  Used Avail Use% Mounted on\n/dev/sda1        50G   20G   28G  42% /"
        self.assertEqual(
            _format_fleet_preview(df_two),
            "/dev/sda1        50G   20G   28G  42% /",
        )

        df_multi = df_two + "\n/dev/sda2       488M  120M  343M  26% /boot"
        self.assertEqual(
            _format_fleet_preview(df_multi),
            "/dev/sda1        50G   20G   28G  42% / (+1 more)",
        )

        free_out = (
            "               total        used        free      shared  buff/cache   available\n"
            "Mem:           7.7Gi       2.1Gi       3.2Gi       120Mi       2.4Gi       5.3Gi"
        )
        self.assertEqual(
            _format_fleet_preview(free_out),
            "Mem:           7.7Gi       2.1Gi       3.2Gi       120Mi       2.4Gi       5.3Gi",
        )

        self.assertEqual(
            _format_fleet_preview(" 18:45:01 up 12 days,  4:10,  1 user,  load average: 0.12, 0.08, 0.02\n"),
            "18:45:01 up 12 days,  4:10,  1 user,  load average: 0.12, 0.08, 0.02",
        )
        self.assertEqual(_format_fleet_preview("", "Connection timed out"), "Connection timed out")

    @unittest.skipIf(_HEADLESS_LINUX, "Requires X11/Wayland DISPLAY on Linux")
    def test_create_app_no_autostart_and_hidden_update_bar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ui.db"
            store = DatabaseStore(db_path)
            store.add_server("srv1", "pw", enabled=True)

            root = create_app(
                auto_start=False,
                env_path=Path(tmp) / ".env",
                db_path=db_path,
                check_updates=False,
            )
            root.withdraw()
            try:
                app = root._app
                root.update_idletasks()
                self.assertFalse(app.is_running)
                self.assertIsNone(app.update_ctrl._after_id)
                assert app.update_ctrl.update_bar is not None
                self.assertEqual(app.update_ctrl.update_bar.winfo_manager(), "")
            finally:
                root._app._on_close()

    @unittest.skipIf(_HEADLESS_LINUX, "Requires X11/Wayland DISPLAY on Linux")
    def test_live_update_controller_bar_and_polling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch("ssh_updater.ui.update_controller.check_latest_release_info", return_value=None):
                root = create_app(
                    auto_start=False,
                    env_path=Path(tmp) / ".env",
                    db_path=Path(tmp) / "live_upd.db",
                    check_updates=True,
                )
                root.withdraw()
                try:
                    app = root._app
                    ctrl = app.update_ctrl
                    self.assertGreater(UPDATE_POLL_INTERVAL_MS, 0)
                    self.assertIsNotNone(ctrl._after_id)
                    assert ctrl.update_bar is not None and ctrl.lbl_update_bar is not None

                    r1 = ReleaseInfo(tag="v3.1.0", html_url="https://github.com/el7ossiney/SSH-Server-Updater/releases/tag/v3.1.0")
                    app.ui_queue.put(("update_available", r1))
                    time.sleep(0.08)
                    root.update()

                    self.assertEqual(ctrl.lbl_update_badge.cget("text"), "Update v3.1.0")
                    self.assertIn("v3.1.0", ctrl.lbl_update_bar.cget("text"))
                    self.assertEqual(ctrl.update_bar.winfo_manager(), "grid")

                    # Dismiss hides bar and duplicate v3.1.0 poll does not re-open it
                    ctrl.dismiss_bar()
                    root.update_idletasks()
                    self.assertEqual(ctrl.update_bar.winfo_manager(), "")

                    app.ui_queue.put(("update_available", r1))
                    time.sleep(0.08)
                    root.update()
                    self.assertEqual(ctrl.update_bar.winfo_manager(), "")

                    # Newer tag v3.2.0 re-opens the bar immediately
                    r2 = ReleaseInfo(tag="v3.2.0", html_url="https://github.com/el7ossiney/SSH-Server-Updater/releases/tag/v3.2.0")
                    app.ui_queue.put(("update_available", r2))
                    time.sleep(0.08)
                    root.update()
                    self.assertEqual(ctrl.update_bar.winfo_manager(), "grid")
                    self.assertIn("v3.2.0", ctrl.lbl_update_bar.cget("text"))
                    self.assertEqual(ctrl.lbl_update_badge.cget("text"), "Update v3.2.0")
                finally:
                    app._on_close()
                    self.assertIsNone(ctrl._after_id)

    def test_update_controller_state_transitions_headless(self) -> None:
        class _FakeWidget:
            def __init__(self) -> None:
                self.text = ""
                self.mapped = False
                self.bindings: dict[str, object] = {}

            def configure(self, **kw) -> None:
                if "text" in kw:
                    self.text = kw["text"]

            def bind(self, event, fn) -> None:
                self.bindings[event] = fn

            def pack(self, **_kw) -> None:
                self.mapped = True

            def grid(self, **_kw) -> None:
                self.mapped = True

            def grid_remove(self) -> None:
                self.mapped = False

            def winfo_ismapped(self) -> bool:
                return self.mapped

        class _FakeRoot:
            def __init__(self) -> None:
                self.scheduled: list[tuple[int, object]] = []
                self.cancelled: list[str] = []

            def after(self, ms: int, fn) -> str:
                self.scheduled.append((ms, fn))
                return f"after-{len(self.scheduled)}"

            def after_cancel(self, token: str) -> None:
                self.cancelled.append(token)

        fake_root = _FakeRoot()
        badge = _FakeWidget()
        bar = _FakeWidget()
        bar_lbl = _FakeWidget()
        ui_q: queue.Queue = queue.Queue()
        ctrl = UpdateController(
            root=fake_root,  # type: ignore[arg-type]
            ui_queue=ui_q,
            lbl_update_badge=badge,  # type: ignore[arg-type]
            set_banner=lambda *_a: None,
            on_close_app=lambda: None,
            check_updates=True,
            app_version="3.0.1",
        )
        ctrl.update_bar = bar  # type: ignore[assignment]
        ctrl.lbl_update_bar = bar_lbl  # type: ignore[assignment]

        with patch("ssh_updater.ui.update_controller.check_latest_release_info", return_value=None):
            ctrl.start()
            self.assertEqual(len(fake_root.scheduled), 1)
            self.assertEqual(fake_root.scheduled[0][0], UPDATE_POLL_INTERVAL_MS)

        r1 = ReleaseInfo(tag="v3.1.0", html_url="https://github.com/el7ossiney/SSH-Server-Updater/releases/tag/v3.1.0")
        ctrl.handle_update_available(r1)
        self.assertTrue(bar.mapped)
        self.assertTrue(badge.mapped)
        self.assertEqual(badge.text, "Update v3.1.0")
        self.assertIn("v3.1.0", bar_lbl.text)

        ctrl.dismiss_bar()
        self.assertFalse(bar.mapped)
        ctrl.handle_update_available(r1)
        self.assertFalse(bar.mapped)

        r2 = ReleaseInfo(tag="v3.2.0", html_url="https://github.com/el7ossiney/SSH-Server-Updater/releases/tag/v3.2.0")
        ctrl.handle_update_available(r2)
        self.assertTrue(bar.mapped)
        self.assertIn("v3.2.0", bar_lbl.text)

        ctrl.stop()
        self.assertIsNone(ctrl._after_id)
        self.assertIn("after-1", fake_root.cancelled)


if __name__ == "__main__":
    unittest.main()
