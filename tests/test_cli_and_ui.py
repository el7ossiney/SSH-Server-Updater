"""Unit tests for headless CLI, maintenance window guard, and desktop UI controllers."""

from contextlib import redirect_stdout
from datetime import datetime
import io
import json
from pathlib import Path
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
from ssh_updater.ui.update_controller import UPDATE_POLL_INTERVAL_MS  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
