"""Unit tests for SSH Server Updater modules, CLI, alerts, and persistence."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ssh_updater import APP_VERSION, resolve_data_dir
from ssh_updater.application.batch_runner import (
    run_batch,
    run_fleet_command,
    run_health_sweep,
    run_rolling_reboot,
)
from ssh_updater.application.cli import run_cli
from ssh_updater.domain.distros import (
    DISTROS,
    build_health_snapshot_script,
    build_test_connection_script,
    build_update_script,
    get_distro,
    get_distro_by_label,
    list_distro_labels,
    parse_exclude_packages,
)
from ssh_updater.domain.maintenance import (
    MaintenanceWindow,
    is_within_window,
    load_maintenance_window,
    save_maintenance_window,
)
from ssh_updater.domain.models import RunLogEntry, ServerRunResult, ServerTarget
import ssh_updater.infrastructure.db_store as db_store_module
from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.infrastructure.env_loader import load_targets, normalize_alias_key, parse_env_file
from ssh_updater.infrastructure.notifier import (
    NotificationConfig,
    notify_batch_summary,
    save_notification_config,
    send_webhook,
    validate_https_url,
)
from ssh_updater.infrastructure.profile_io import export_profile, import_profile
from ssh_updater.infrastructure.scheduler import (
    ScheduleSpec,
    build_command_parts,
    install_schedule,
    query_schedule,
    remove_schedule,
    validate_schedule_name,
    validate_time_hhmm,
)
from ssh_updater.infrastructure.secret_box import protect_secret, unprotect_secret
from ssh_updater.infrastructure.ssh_config_parser import parse_ssh_config_hosts
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner
from ssh_updater.infrastructure.update_checker import (
    ReleaseInfo,
    check_latest_release,
    check_latest_release_info,
    download_and_verify_release,
    launch_windows_installer,
    parse_sha256sums,
    parse_version,
)
from ssh_updater.ui.app import _format_fleet_preview

_ORIG_PROTECT = db_store_module.protect_secret
_ORIG_UNPROTECT = db_store_module.unprotect_secret


def _ci_mock_protect(plaintext: str) -> bytes:
    if not plaintext:
        return b""
    masked = bytes(b ^ 0x5A for b in plaintext.encode("utf-8"))
    return b"CI_ENC:" + masked


def _ci_mock_unprotect(blob: bytes) -> str:
    if not blob:
        return ""
    raw = bytes(blob)
    if raw.startswith(b"CI_ENC:"):
        return bytes(b ^ 0x5A for b in raw[7:]).decode("utf-8")
    return _ORIG_UNPROTECT(blob)


def setUpModule() -> None:
    if sys.platform != "win32":
        db_store_module.protect_secret = _ci_mock_protect
        db_store_module.unprotect_secret = _ci_mock_unprotect


def tearDownModule() -> None:
    db_store_module.protect_secret = _ORIG_PROTECT
    db_store_module.unprotect_secret = _ORIG_UNPROTECT


class FakeStdin:
    def __init__(self) -> None:
        self.written = bytearray()
        self.flushed = False
        self.closed = False

    def write(self, data: bytes) -> None:
        self.written.extend(data)

    def flush(self) -> None:
        self.flushed = True

    def close(self) -> None:
        self.closed = True


class FakeStdout:
    def __init__(self, lines: list[bytes], on_yield=None) -> None:
        self._lines = list(lines)
        self._on_yield = on_yield

    def __iter__(self):
        for line in self._lines:
            yield line
            if self._on_yield is not None:
                self._on_yield(line)


class FakePopenProcess:
    def __init__(self, lines: list[bytes], exit_code: int = 0, on_yield=None) -> None:
        self.stdin = FakeStdin()
        self.stdout = FakeStdout(lines, on_yield=on_yield)
        self._exit_code = exit_code
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True

    def wait(self) -> int:
        return self._exit_code


class TestEnvLoader(unittest.TestCase):
    def test_missing_env_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / ".env"
            self.assertEqual(parse_env_file(missing), {})
            self.assertEqual(load_targets(missing), [])

    def test_parse_and_load_targets_with_overrides_and_special_chars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "# Comment line",
                        "",
                        "export SSH_ALIASES = web1, prod-db , web1, vps.eu ",
                        'SUDO_PASSWORD="p@ss#word=1,2:3$ \\"quoted\\" \\\\slash\\\\"',
                        "SUDO_PASSWORD_PROD_DB='single # = , $ : keep'",
                        "DISTRO=debian_ubuntu",
                        "DISTRO_PROD_DB=rhel_fedora",
                    ]
                ),
                encoding="utf-8",
            )

            self.assertEqual(normalize_alias_key("prod-db"), "SUDO_PASSWORD_PROD_DB")
            self.assertEqual(normalize_alias_key("vps.eu"), "SUDO_PASSWORD_VPS_EU")

            targets = load_targets(env_file)
            self.assertEqual([t.alias for t in targets], ["web1", "prod-db", "vps.eu"])
            self.assertEqual(targets[0].sudo_password, 'p@ss#word=1,2:3$ "quoted" \\slash\\')
            self.assertEqual(targets[1].sudo_password, "single # = , $ : keep")
            self.assertEqual(targets[2].sudo_password, 'p@ss#word=1,2:3$ "quoted" \\slash\\')
            self.assertEqual([t.distro for t in targets], ["debian_ubuntu", "rhel_fedora", "debian_ubuntu"])


class TestSshAliasRunner(unittest.TestCase):
    def test_zero_updates_skips_upgrade(self) -> None:
        captured_cmds: list[list[str]] = []
        proc = FakePopenProcess(
            lines=[
                b"__STAGE__:UPDATE\n",
                b"Hit:1 http://archive.ubuntu.com/ubuntu jammy InRelease\n",
                b"__UPDATES_COUNT__:0\n",
                b"__NO_UPDATES__\n",
                b"__STAGE__:CHECK_REBOOT\n",
                b"__NO_REBOOT__\n",
            ],
            exit_code=0,
        )

        def factory(cmd, **_kwargs):
            captured_cmds.append(cmd)
            return proc

        runner = SshAliasRunner(popen_factory=factory)
        outputs: list[str] = []
        stages: list[str] = []

        res = runner.run_server(
            target=ServerTarget(alias="web1", sudo_password="secret-pw"),
            on_output=outputs.append,
            on_stage=stages.append,
            cancel_event=threading.Event(),
        )

        self.assertTrue(res.success)
        self.assertEqual(res.updates_found, 0)
        self.assertFalse(res.upgraded)
        self.assertFalse(res.reboot_required)
        self.assertEqual(res.reboot_packages, [])
        self.assertNotIn("upgrading", stages)
        self.assertEqual(stages, ["connecting", "updating", "checking_reboot"])
        self.assertEqual(bytes(proc.stdin.written), b"secret-pw\n")
        self.assertTrue(proc.stdin.closed)
        self.assertEqual(captured_cmds[0][-2:], ["web1", captured_cmds[0][-1]])

    def test_updates_available_and_reboot_required_hides_markers(self) -> None:
        proc = FakePopenProcess(
            lines=[
                b"__STAGE__:UPDATE\n",
                b"Reading package lists...\n",
                b"__UPDATES_COUNT__:2\n",
                b"Inst linux-image-6.8.0 [6.8.0-1] (6.8.0-2 Ubuntu)\n",
                b"Inst libc6 [2.35-0] (2.35-1 Ubuntu)\n",
                b"__STAGE__:UPGRADE\n",
                b"Setting up linux-image-6.8.0...\n",
                b"__UPGRADED__:2\n",
                b"__STAGE__:CHECK_REBOOT\n",
                b"__REBOOT_REQUIRED__\n",
                b"__REBOOT_PKG__:linux-image-6.8.0\n",
                b"__REBOOT_PKG__:libc6\n",
                b"__REBOOT_PKG__:linux-image-6.8.0\n",
            ],
            exit_code=0,
        )
        runner = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc)
        outputs: list[str] = []
        stages: list[str] = []

        res = runner.run_server(
            target=ServerTarget(alias="prod-db", sudo_password="pw"),
            on_output=outputs.append,
            on_stage=stages.append,
            cancel_event=threading.Event(),
        )

        self.assertTrue(res.success)
        self.assertEqual(res.updates_found, 2)
        self.assertTrue(res.upgraded)
        self.assertTrue(res.reboot_required)
        self.assertEqual(res.reboot_packages, ["linux-image-6.8.0", "libc6"])
        self.assertEqual(stages, ["connecting", "updating", "upgrading", "checking_reboot"])

        joined_output = "".join(outputs)
        self.assertIn("Setting up linux-image-6.8.0...", joined_output)
        self.assertNotIn("__STAGE__:", joined_output)
        self.assertNotIn("__REBOOT_PKG__:", joined_output)
        self.assertNotIn("__UPDATES_COUNT__:", joined_output)

    def test_zero_updates_but_reboot_already_required_without_pkgs(self) -> None:
        proc = FakePopenProcess(
            lines=[
                b"__STAGE__:UPDATE\n",
                b"__UPDATES_COUNT__:0\n",
                b"__NO_UPDATES__\n",
                b"__STAGE__:CHECK_REBOOT\n",
                b"__REBOOT_REQUIRED__\n",
            ],
            exit_code=0,
        )
        runner = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc)
        res = runner.run_server(
            target=ServerTarget(alias="web2", sudo_password="pw"),
            on_output=lambda _s: None,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertTrue(res.success)
        self.assertEqual(res.updates_found, 0)
        self.assertFalse(res.upgraded)
        self.assertTrue(res.reboot_required)
        self.assertEqual(res.reboot_packages, [])

    def test_wrong_sudo_password_returns_error_and_never_logs_secret(self) -> None:
        secret = "my-super-secret-sudo-pw"
        proc = FakePopenProcess(
            lines=[
                b"sudo: 1 incorrect password attempt\n",
                f"debug echo {secret}\n".encode("utf-8"),
            ],
            exit_code=1,
        )
        runner = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc)
        outputs: list[str] = []

        res = runner.run_server(
            target=ServerTarget(alias="web1", sudo_password=secret),
            on_output=outputs.append,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertFalse(res.success)
        self.assertIn("Sudo authentication failed", res.error_message)
        self.assertNotIn(secret, "".join(outputs))
        self.assertNotIn(secret, res.error_message)

    def test_ssh_failure_returns_clear_error(self) -> None:
        proc = FakePopenProcess(
            lines=[b"ubuntu@10.0.0.5: Permission denied (publickey).\n"],
            exit_code=255,
        )
        runner = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc)
        res = runner.run_server(
            target=ServerTarget(alias="web1", sudo_password="pw"),
            on_output=lambda _s: None,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertFalse(res.success)
        self.assertIn("Permission denied", res.error_message)

    def test_cancelled_mid_stream_terminates_process(self) -> None:
        cancel_event = threading.Event()
        proc = FakePopenProcess(
            lines=[
                b"__STAGE__:UPDATE\n",
                b"Fetching packages...\n",
                b"Should not be processed\n",
            ],
            exit_code=0,
        )
        runner = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc)

        def on_output(line: str) -> None:
            if "Fetching packages..." in line:
                cancel_event.set()

        res = runner.run_server(
            target=ServerTarget(alias="web1", sudo_password="pw"),
            on_output=on_output,
            on_stage=lambda _s: None,
            cancel_event=cancel_event,
        )
        self.assertFalse(res.success)
        self.assertTrue(res.cancelled)
        self.assertTrue(proc.terminated)

    def test_reboot_server_cases(self) -> None:
        # Exit 0
        proc_ok = FakePopenProcess(lines=[], exit_code=0)
        runner_ok = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_ok)
        ok0, msg0 = runner_ok.reboot_server(
            ServerTarget(alias="web1", sudo_password="pw"),
            on_output=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertTrue(ok0)
        self.assertIn("Reboot initiated", msg0)

        # Exit 255 disconnect
        proc_255 = FakePopenProcess(
            lines=[b"Connection to web1 closed by remote host.\n"],
            exit_code=255,
        )
        runner_255 = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_255)
        ok255, msg255 = runner_255.reboot_server(
            ServerTarget(alias="web1", sudo_password="pw"),
            on_output=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertTrue(ok255)
        self.assertIn("Reboot initiated", msg255)

        # Wrong sudo password
        proc_bad = FakePopenProcess(
            lines=[b"sudo: 1 incorrect password attempt\n"],
            exit_code=1,
        )
        runner_bad = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_bad)
        ok_bad, msg_bad = runner_bad.reboot_server(
            ServerTarget(alias="web1", sudo_password="wrong"),
            on_output=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertFalse(ok_bad)
        self.assertIn("Sudo authentication failed", msg_bad)

    def test_terminate_active_cleans_up_running_process(self) -> None:
        runner_idle = SshAliasRunner()
        runner_idle.terminate_active()  # Safe no-op when idle

        started = threading.Event()
        release = threading.Event()

        class BlockingStdout:
            def __iter__(self):
                yield b"__STAGE__:UPDATE\n"
                started.set()
                release.wait(timeout=2.0)

        class BlockingProc:
            def __init__(self) -> None:
                self.stdin = FakeStdin()
                self.stdout = BlockingStdout()
                self.terminated = False

            def terminate(self) -> None:
                self.terminated = True
                release.set()

            def wait(self) -> int:
                return 0

        proc = BlockingProc()
        runner = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc)
        cancel_event = threading.Event()
        results: list = []

        t = threading.Thread(
            target=lambda: results.append(
                runner.run_server(
                    target=ServerTarget(alias="web1", sudo_password="pw"),
                    on_output=lambda _s: None,
                    on_stage=lambda _s: None,
                    cancel_event=cancel_event,
                )
            ),
            daemon=True,
        )
        t.start()
        self.assertTrue(started.wait(timeout=2.0))

        cancel_event.set()
        runner.terminate_active()
        t.join(timeout=2.0)

        self.assertTrue(proc.terminated)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].cancelled)
        runner.terminate_active()  # Cleared after finish, safe no-op


class TestSecretBox(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI test")
    def test_dpapi_roundtrip_and_empty(self) -> None:
        self.assertEqual(protect_secret(""), b"")
        self.assertEqual(unprotect_secret(b""), "")

        for secret in [
            "simple-password",
            "p@ss#word=1,2:3$ عربي 🔐 !",
        ]:
            blob = protect_secret(secret)
            self.assertIsInstance(blob, bytes)
            self.assertGreater(len(blob), 0)
            self.assertNotIn(secret.encode("utf-8"), blob)
            self.assertEqual(unprotect_secret(blob), secret)


class TestDatabaseStore(unittest.TestCase):
    def test_servers_crud_encryption_and_last_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "updater.db"
            store = DatabaseStore(db_path)

            id1 = store.add_server("web1", "pw-one", enabled=True, notes="Primary web")
            id2 = store.add_server("db1", "pw-two", enabled=False, notes="Standby")
            self.assertGreater(id1, 0)
            self.assertGreater(id2, id1)

            with self.assertRaises(ValueError):
                store.add_server("web1", "dup")

            # Raw BLOB on disk must NOT contain plaintext password
            raw_conn = sqlite3.connect(str(db_path))
            raw_blob = raw_conn.execute(
                "SELECT sudo_password_enc FROM servers WHERE id = ?", (id1,)
            ).fetchone()[0]
            raw_conn.close()
            self.assertNotIn(b"pw-one", bytes(raw_blob))

            all_servers = store.list_servers(only_enabled=False)
            self.assertEqual([s.alias for s in all_servers], ["web1", "db1"])
            self.assertEqual(all_servers[0].sudo_password, "pw-one")
            self.assertEqual(all_servers[1].sudo_password, "pw-two")

            enabled_only = store.list_servers(only_enabled=True)
            self.assertEqual([s.alias for s in enabled_only], ["web1"])

            # Update without changing password
            store.update_server(id1, "web1", sudo_password=None, enabled=True, notes="Updated note")
            after_preserve = store.list_servers()[0]
            self.assertEqual(after_preserve.sudo_password, "pw-one")
            self.assertEqual(after_preserve.notes, "Updated note")

            # Update password + enable db1
            store.update_server(id2, "db1", sudo_password="new-db-pw", enabled=True, notes="")
            db1 = [s for s in store.list_servers() if s.alias == "db1"][0]
            self.assertEqual(db1.sudo_password, "new-db-pw")
            self.assertTrue(db1.enabled)

            # Update last run summary
            store.update_server_last_run(
                alias="web1",
                status="upgraded",
                updates_found=3,
                reboot_required=True,
                reboot_packages=["linux-image-6.8.0"],
                finished_at="2026-12-05 17:40:00",
            )
            web1 = [s for s in store.list_servers() if s.alias == "web1"][0]
            self.assertEqual(web1.last_status, "upgraded")
            self.assertEqual(web1.last_updates, 3)
            self.assertTrue(web1.last_reboot_required)
            self.assertEqual(web1.last_reboot_packages, ["linux-image-6.8.0"])

            store.delete_server(id2)
            self.assertEqual([s.alias for s in store.list_servers()], ["web1"])

    def test_import_from_env_only_when_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            env_path = tmp_dir / ".env"
            env_path.write_text("SSH_ALIASES=alpha,beta\nSUDO_PASSWORD=sharedpw\n", encoding="utf-8")
            store = DatabaseStore(tmp_dir / "updater.db")

            self.assertEqual(store.import_from_env_if_empty(env_path), 2)
            self.assertEqual([s.alias for s in store.list_servers()], ["alpha", "beta"])
            self.assertEqual([s.sudo_password for s in store.list_servers()], ["sharedpw", "sharedpw"])

            # Adding another entry to .env must not re-import when servers already exist
            env_path.write_text("SSH_ALIASES=alpha,beta,gamma\nSUDO_PASSWORD=other\n", encoding="utf-8")
            self.assertEqual(store.import_from_env_if_empty(env_path), 0)
            self.assertEqual([s.alias for s in store.list_servers()], ["alpha", "beta"])

    def test_run_logs_record_filter_and_get(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DatabaseStore(Path(tmp) / "updater.db")

            id1 = store.record_run(
                RunLogEntry(
                    alias="web1",
                    action="update",
                    batch_id="20261205-174000",
                    started_at="2026-12-05 17:40:00",
                    finished_at="2026-12-05 17:40:05",
                    duration_sec=5.0,
                    status="up_to_date",
                    success=True,
                    updates_found=0,
                    upgraded=False,
                    reboot_required=False,
                    output_log="Hit:1 jammy InRelease\n",
                )
            )
            id2 = store.record_run(
                RunLogEntry(
                    alias="db1",
                    action="update",
                    batch_id="20261205-174000",
                    started_at="2026-12-05 17:40:06",
                    finished_at="2026-12-05 17:40:20",
                    duration_sec=14.0,
                    status="upgraded",
                    success=True,
                    updates_found=2,
                    upgraded=True,
                    reboot_required=True,
                    reboot_packages=["linux-image-6.8.0", "libc6"],
                    output_log="Upgraded 2 packages\n",
                )
            )
            weird_alias = "host'; DROP TABLE run_logs;--"
            id3 = store.record_run(
                RunLogEntry(
                    alias=weird_alias,
                    action="reboot",
                    batch_id="20261205-174100",
                    started_at="2026-12-05 17:41:00",
                    finished_at="2026-12-05 17:41:02",
                    duration_sec=2.0,
                    status="reboot_initiated",
                    success=True,
                    output_log="Connection closed by '; DROP TABLE servers;--\n",
                )
            )

            recent_all = store.list_recent_logs(limit=2)
            self.assertEqual([e.id for e in recent_all], [id3, id2])

            recent_db1 = store.list_recent_logs(alias="db1")
            self.assertEqual(len(recent_db1), 1)
            self.assertEqual(recent_db1[0].id, id2)
            self.assertEqual(recent_db1[0].reboot_packages, ["linux-image-6.8.0", "libc6"])

            self.assertEqual(store.list_logged_aliases(), ["db1", weird_alias, "web1"])

            full_entry = store.get_log_by_id(id1)
            self.assertIsNotNone(full_entry)
            self.assertEqual(full_entry.output_log, "Hit:1 jammy InRelease\n")
            self.assertIsNone(store.get_log_by_id(999999))

    def test_legacy_db_migrates_distro_column_and_persists_distro(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE servers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    alias TEXT NOT NULL UNIQUE,
                    sudo_password_enc BLOB NOT NULL DEFAULT X'',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    last_run_at TEXT NOT NULL DEFAULT '',
                    last_status TEXT NOT NULL DEFAULT '',
                    last_updates INTEGER NOT NULL DEFAULT 0,
                    last_reboot_required INTEGER NOT NULL DEFAULT 0,
                    last_reboot_packages TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                "INSERT INTO servers (alias, sudo_password_enc, created_at) VALUES (?, ?, ?)",
                ("legacy-web", sqlite3.Binary(db_store_module.protect_secret("oldpw")), "2026-12-05 17:00:00"),
            )
            conn.commit()
            conn.close()

            store = DatabaseStore(db_path)
            servers = store.list_servers()
            self.assertEqual(len(servers), 1)
            self.assertEqual(servers[0].alias, "legacy-web")
            self.assertEqual(servers[0].distro, "auto")
            self.assertEqual(servers[0].sudo_password, "oldpw")

            fedora_id = store.add_server("fedora1", "pw", distro="rhel_fedora")
            store.update_server(fedora_id, "fedora1", None, True, distro="arch")
            updated = [s for s in store.list_servers() if s.id == fedora_id][0]
            self.assertEqual(updated.distro, "arch")


class TestDistros(unittest.TestCase):
    def test_all_distro_scripts_are_single_line_without_single_quotes(self) -> None:
        labels = list_distro_labels()
        self.assertEqual(len(labels), len(DISTROS))
        for spec in DISTROS:
            script = build_update_script(spec.key)
            self.assertNotIn("'", script, f"Single quote found in {spec.key}")
            self.assertNotIn("\n", script, f"Newline found in {spec.key}")
            for marker in (
                "__STAGE__:UPDATE",
                "__STAGE__:UPGRADE",
                "__STAGE__:CHECK_REBOOT",
                "__REBOOT_REQUIRED__",
                "__NO_REBOOT__",
            ):
                self.assertIn(marker, script, f"Missing {marker} in {spec.key}")
            self.assertEqual(get_distro_by_label(spec.label).key, spec.key)

        auto_script = build_update_script("auto")
        for pm in ("apt-get", "dnf", "yum", "pacman", "zypper", "apk"):
            self.assertIn(pm, auto_script)
        self.assertIn("df -Pk", auto_script)
        self.assertIn("__LOW_DISK__", auto_script)

        # Verify check_only=True scripts omit all upgrade install commands
        forbidden_upgrade_cmds = (
            "apt-get upgrade",
            "dnf upgrade",
            "yum update",
            "pacman -Su",
            "zypper --non-interactive update",
            "apk upgrade",
        )
        for spec in DISTROS:
            dry_script = build_update_script(spec.key, check_only=True)
            self.assertNotIn("'", dry_script)
            self.assertNotIn("\n", dry_script)
            self.assertIn("__CHECK_ONLY__", dry_script)
            for forbidden in forbidden_upgrade_cmds:
                self.assertNotIn(forbidden, dry_script, f"Forbidden '{forbidden}' in dry-run {spec.key}")

        with self.assertRaises(ValueError):
            get_distro("unknown_os")

    def test_runner_uses_selected_distro_script_and_hides_distro_marker(self) -> None:
        captured: list[str] = []

        def make_factory(lines: list[bytes]):
            def factory(cmd, **_kwargs):
                captured.append(cmd[-1])
                return FakePopenProcess(lines=lines, exit_code=0)

            return factory

        runner_dnf = SshAliasRunner(
            popen_factory=make_factory(
                [
                    b"__DISTRO__:rhel_fedora\n",
                    b"__STAGE__:UPDATE\n",
                    b"__UPDATES_COUNT__:0\n",
                    b"__NO_UPDATES__\n",
                    b"__STAGE__:CHECK_REBOOT\n",
                    b"__NO_REBOOT__\n",
                ]
            )
        )
        out_dnf: list[str] = []
        res_dnf = runner_dnf.run_server(
            target=ServerTarget(alias="rhel1", sudo_password="pw", distro="rhel_fedora"),
            on_output=out_dnf.append,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertTrue(res_dnf.success)
        self.assertIn("dnf -q check-update", captured[-1])
        self.assertNotIn("__DISTRO__:", "".join(out_dnf))

        runner_arch = SshAliasRunner(
            popen_factory=make_factory(
                [
                    b"__DISTRO__:arch\n",
                    b"__STAGE__:UPDATE\n",
                    b"__UPDATES_COUNT__:0\n",
                    b"__NO_UPDATES__\n",
                    b"__STAGE__:CHECK_REBOOT\n",
                    b"__NO_REBOOT__\n",
                ]
            )
        )
        res_arch = runner_arch.run_server(
            target=ServerTarget(alias="arch1", sudo_password="pw", distro="arch"),
            on_output=lambda _s: None,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertTrue(res_arch.success)
        self.assertIn("pacman -Sy --noconfirm", captured[-1])

    def test_check_only_and_low_disk_and_concurrent_terminate(self) -> None:
        # 1. Check-only mode reports updates without upgrading
        proc_dry = FakePopenProcess(
            lines=[
                b"__DISTRO__:debian_ubuntu\n",
                b"__STAGE__:UPDATE\n",
                b"__UPDATES_COUNT__:3\n",
                b"Inst curl [7.81] (7.82 Ubuntu)\n",
                b"__CHECK_ONLY__\n",
                b"__STAGE__:CHECK_REBOOT\n",
                b"__NO_REBOOT__\n",
            ],
            exit_code=0,
        )
        dry_runner = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_dry)
        dry_outputs: list[str] = []
        dry_res = dry_runner.run_server(
            target=ServerTarget(alias="web1", sudo_password="pw"),
            on_output=dry_outputs.append,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
            check_only=True,
        )
        self.assertTrue(dry_res.success)
        self.assertTrue(dry_res.check_only)
        self.assertEqual(dry_res.updates_found, 3)
        self.assertFalse(dry_res.upgraded)
        self.assertNotIn("__CHECK_ONLY__", "".join(dry_outputs))

        # 2. Low disk abort returns clear error and hides raw marker
        proc_disk = FakePopenProcess(
            lines=[
                b"__STAGE__:UPDATE\n",
                b"__UPDATES_COUNT__:2\n",
                b"__LOW_DISK__:/boot:18MB\n",
            ],
            exit_code=28,
        )
        disk_runner = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_disk)
        disk_outputs: list[str] = []
        disk_res = disk_runner.run_server(
            target=ServerTarget(alias="web1", sudo_password="pw"),
            on_output=disk_outputs.append,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertFalse(disk_res.success)
        self.assertIn("Low disk space on /boot (18MB free)", disk_res.error_message)
        self.assertNotIn("__LOW_DISK__", "".join(disk_outputs))

        # 3. terminate_active terminates multiple concurrent processes
        started1, started2 = threading.Event(), threading.Event()
        rel1, rel2 = threading.Event(), threading.Event()

        class ConcurrentProc:
            def __init__(self, started_ev, release_ev) -> None:
                self.stdin = FakeStdin()
                self._started = started_ev
                self._release = release_ev
                self.terminated = False

                class _Out:
                    def __iter__(_self):
                        yield b"__STAGE__:UPDATE\n"
                        started_ev.set()
                        release_ev.wait(timeout=2.0)

                self.stdout = _Out()

            def terminate(self) -> None:
                self.terminated = True
                self._release.set()

            def wait(self) -> int:
                return 0

        p1 = ConcurrentProc(started1, rel1)
        p2 = ConcurrentProc(started2, rel2)
        procs = [p1, p2]
        lock = threading.Lock()

        def concurrent_factory(*_a, **_kw):
            with lock:
                return procs.pop(0)

        conc_runner = SshAliasRunner(popen_factory=concurrent_factory)
        cancel_ev = threading.Event()
        t1 = threading.Thread(
            target=lambda: conc_runner.run_server(
                ServerTarget(alias="s1", sudo_password="pw"),
                lambda _s: None,
                lambda _s: None,
                cancel_ev,
            ),
            daemon=True,
        )
        t2 = threading.Thread(
            target=lambda: conc_runner.run_server(
                ServerTarget(alias="s2", sudo_password="pw"),
                lambda _s: None,
                lambda _s: None,
                cancel_ev,
            ),
            daemon=True,
        )
        t1.start()
        t2.start()
        self.assertTrue(started1.wait(timeout=2.0))
        self.assertTrue(started2.wait(timeout=2.0))

        cancel_ev.set()
        conc_runner.terminate_active()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        self.assertTrue(p1.terminated)
        self.assertTrue(p2.terminated)


class TestSshConfigParser(unittest.TestCase):
    def test_missing_config_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(parse_ssh_config_hosts(Path(tmp) / "missing_config"), [])

    def test_parses_hosts_includes_cycles_and_skips_wildcards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conf_d = root / "conf.d"
            conf_d.mkdir()
            main_cfg = root / "config"
            sub_cfg = conf_d / "prod.conf"

            # Includes back-reference to main_cfg to verify cycle protection
            sub_cfg.write_text(
                "\n".join(
                    [
                        "Include ../config",
                        "Host prod-api prod-db !prod-excluded *.internal",
                        "  HostName 10.20.30.40",
                        "  User deploy",
                    ]
                ),
                encoding="utf-8",
            )
            main_cfg.write_text(
                "\n".join(
                    [
                        "# Main SSH config",
                        "Include conf.d/*.conf",
                        "",
                        "Host web1 # primary web",
                        "  HostName=192.168.1.10",
                        "  User ubuntu",
                        "",
                        "Host web1",
                        "  HostName 192.168.1.99",
                        "",
                        "Host * ?host !excluded",
                        "  ServerAliveInterval 60",
                        "",
                        "Match host *.example.com",
                        "  User ignored_match_user",
                    ]
                ),
                encoding="utf-8",
            )

            hosts = parse_ssh_config_hosts(main_cfg)
            self.assertEqual([h.alias for h in hosts], ["prod-api", "prod-db", "web1"])
            self.assertEqual(hosts[0].hostname, "10.20.30.40")
            self.assertEqual(hosts[0].user, "deploy")
            self.assertEqual(hosts[2].hostname, "192.168.1.10")
            self.assertEqual(hosts[2].user, "ubuntu")


class TestV11Features(unittest.TestCase):
    def test_distros_autoremove_and_test_connection_script(self) -> None:
        probe = build_test_connection_script()
        self.assertNotIn("'", probe)
        self.assertNotIn("\n", probe)
        for marker in ("__DISTRO__:", "__OS__:", "__DISK_FREE__:"):
            self.assertIn(marker, probe)

        deb_auto = build_update_script("debian_ubuntu", check_only=False, autoremove=True)
        self.assertIn("apt-get autoremove -y", deb_auto)
        self.assertNotIn("'", deb_auto)

        dnf_auto = build_update_script("rhel_fedora", check_only=False, autoremove=True)
        self.assertIn("dnf autoremove -y", dnf_auto)
        self.assertNotIn("'", dnf_auto)

        # Dry-run must still omit upgrades and autoremove
        dry_auto = build_update_script("debian_ubuntu", check_only=True, autoremove=True)
        self.assertNotIn("apt-get upgrade", dry_auto)
        self.assertNotIn("apt-get autoremove", dry_auto)

    def test_db_groups_migration_prune_and_exports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "v10.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE servers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    alias TEXT NOT NULL UNIQUE,
                    sudo_password_enc BLOB NOT NULL DEFAULT X'',
                    distro TEXT NOT NULL DEFAULT 'auto',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    last_run_at TEXT NOT NULL DEFAULT '',
                    last_status TEXT NOT NULL DEFAULT '',
                    last_updates INTEGER NOT NULL DEFAULT 0,
                    last_reboot_required INTEGER NOT NULL DEFAULT 0,
                    last_reboot_packages TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                "INSERT INTO servers (alias, sudo_password_enc, distro, created_at) VALUES (?, ?, ?, ?)",
                ("old-box", sqlite3.Binary(db_store_module.protect_secret("pw")), "debian_ubuntu", "2026-12-05 17:00:00"),
            )
            conn.commit()
            conn.close()

            store = DatabaseStore(db_path)
            migrated = store.list_servers()
            self.assertEqual(migrated[0].group_name, "General")
            self.assertFalse(migrated[0].autoremove)

            store.add_server("prod-api", "pw1", distro="rhel_fedora", group_name="Production", autoremove=True)
            store.add_server("lab-1", "pw2", distro="arch", group_name="HomeLab", autoremove=False)

            self.assertEqual(store.list_groups(), ["General", "HomeLab", "Production"])
            prod_servers = store.list_servers(group_name="Production")
            self.assertEqual([s.alias for s in prod_servers], ["prod-api"])
            self.assertTrue(prod_servers[0].autoremove)

            old_ts = (datetime.now() - timedelta(days=45)).strftime("%Y-%m-%d %H:%M:%S")
            now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            store.record_run(
                RunLogEntry(
                    alias="old-box",
                    action="update",
                    batch_id="b1",
                    started_at=old_ts,
                    finished_at=old_ts,
                    duration_sec=2.0,
                    status="up_to_date",
                    success=True,
                    output_log="old log\n",
                )
            )
            store.record_run(
                RunLogEntry(
                    alias="prod-api",
                    action="update",
                    batch_id="b2",
                    started_at=now_ts,
                    finished_at=now_ts,
                    duration_sec=3.5,
                    status="upgraded",
                    success=True,
                    updates_found=2,
                    upgraded=True,
                    output_log="recent log\n",
                )
            )

            csv_path = tmp_dir / "logs.csv"
            txt_path = tmp_dir / "logs.txt"
            self.assertEqual(store.export_logs_csv(csv_path), 2)
            self.assertEqual(store.export_logs_txt(txt_path), 2)
            self.assertIn("prod-api", csv_path.read_text(encoding="utf-8-sig"))
            self.assertIn("recent log", txt_path.read_text(encoding="utf-8"))

            deleted = store.prune_logs_older_than(30)
            self.assertEqual(deleted, 1)
            remaining = store.list_recent_logs()
            self.assertEqual([r.alias for r in remaining], ["prod-api"])

    def test_runner_test_connection_and_autoremove_flag(self) -> None:
        proc_ok = FakePopenProcess(
            lines=[
                b"__DISTRO__:debian_ubuntu\n",
                b"__OS__:Ubuntu 24.04.1 LTS\n",
                b"__DISK_FREE__:15360MB\n",
            ],
            exit_code=0,
        )
        runner_ok = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_ok)
        ok, msg, detected = runner_ok.test_connection(
            ServerTarget(alias="web1", sudo_password="pw"),
            on_output=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertTrue(ok)
        self.assertEqual(detected, "debian_ubuntu")
        self.assertIn("Ubuntu 24.04.1 LTS", msg)
        self.assertIn("15360MB", msg)

        proc_fail = FakePopenProcess(
            lines=[b"sudo: 1 incorrect password attempt\n"],
            exit_code=1,
        )
        runner_fail = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_fail)
        ok_f, msg_f, det_f = runner_fail.test_connection(
            ServerTarget(alias="web1", sudo_password="wrong"),
            on_output=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertFalse(ok_f)
        self.assertEqual(det_f, "")
        self.assertIn("Sudo authentication failed", msg_f)

        captured_cmd: list[str] = []

        def cap_factory(cmd, **_kw):
            captured_cmd.append(cmd[-1])
            return FakePopenProcess(lines=[b"__STAGE__:UPDATE\n__NO_UPDATES__\n__NO_REBOOT__\n"], exit_code=0)

        runner_auto = SshAliasRunner(popen_factory=cap_factory)
        runner_auto.run_server(
            ServerTarget(alias="web1", sudo_password="pw", distro="debian_ubuntu", autoremove=True),
            on_output=lambda _s: None,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertIn("apt-get autoremove -y", captured_cmd[0])

    def test_group_crud_rename_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DatabaseStore(Path(tmp) / "groups.db")
            self.assertEqual(store.list_groups(), ["General"])

            created = store.add_group("Clients")
            self.assertEqual(created, "Clients")
            self.assertEqual(store.list_groups(), ["Clients", "General"])
            self.assertEqual(store.list_group_counts(), [("Clients", 0), ("General", 0)])

            for bad in ("", "   ", "All Groups", "clients"):
                with self.assertRaises(ValueError):
                    store.add_group(bad)

            store.add_server("client-web", "pw", group_name="Clients")
            self.assertEqual(store.list_group_counts(), [("Clients", 1), ("General", 0)])

            store.rename_group("Clients", "VIP Clients")
            self.assertEqual(store.list_groups(), ["General", "VIP Clients"])
            self.assertEqual([s.alias for s in store.list_servers(group_name="VIP Clients")], ["client-web"])

            with self.assertRaises(ValueError):
                store.rename_group("General", "Default")
            with self.assertRaises(ValueError):
                store.delete_group("General")

            reassigned = store.delete_group("VIP Clients")
            self.assertEqual(reassigned, 1)
            self.assertEqual(store.list_groups(), ["General"])
            self.assertEqual(store.list_servers()[0].group_name, "General")


class _FakeHttpResponse:
    def __init__(self, body: bytes = b"{}", status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class TestV20Features(unittest.TestCase):
    def test_distros_security_only_scripts(self) -> None:
        deb_sec = build_update_script("debian_ubuntu", security_only=True)
        self.assertNotIn("'", deb_sec)
        self.assertNotIn("\n", deb_sec)
        self.assertIn('grep -i "security"', deb_sec)
        self.assertIn("apt-get install -y --only-upgrade", deb_sec)

        rhel_sec = build_update_script("rhel_fedora", security_only=True)
        self.assertNotIn("'", rhel_sec)
        self.assertNotIn("\n", rhel_sec)
        self.assertIn("--security", rhel_sec)

        alpine_sec = build_update_script("alpine", security_only=True)
        self.assertNotIn("'", alpine_sec)
        self.assertNotIn("\n", alpine_sec)

    def test_runner_health_check_pass_and_fail(self) -> None:
        captured_cmds: list[list[str]] = []

        # Case 1: upgrade succeeds and health check returns exit 0
        procs_ok = [
            FakePopenProcess(
                lines=[
                    b"__UPDATES_COUNT__:1\n",
                    b"Inst curl [1.0] (1.1)\n",
                    b"__UPGRADED__:1\n",
                    b"__NO_REBOOT__\n",
                ],
                exit_code=0,
            ),
            FakePopenProcess(lines=[b"active\n"], exit_code=0),
        ]

        def factory_ok(cmd, **_kwargs):
            captured_cmds.append(list(cmd))
            return procs_ok.pop(0)

        runner_ok = SshAliasRunner(popen_factory=factory_ok)
        res_ok = runner_ok.run_server(
            target=ServerTarget(
                alias="web1",
                sudo_password="pw",
                health_check_cmd="systemctl is-active nginx",
            ),
            on_output=lambda _s: None,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertTrue(res_ok.success)
        self.assertTrue(res_ok.upgraded)
        self.assertIs(res_ok.health_ok, True)
        self.assertEqual(len(captured_cmds), 2)
        self.assertIn("systemctl is-active nginx", captured_cmds[1][-1])

        # Case 2: health check fails with non-zero exit code
        procs_fail = [
            FakePopenProcess(
                lines=[b"__UPDATES_COUNT__:1\n", b"__UPGRADED__:1\n", b"__NO_REBOOT__\n"],
                exit_code=0,
            ),
            FakePopenProcess(lines=[b"inactive\n"], exit_code=3),
        ]
        runner_fail = SshAliasRunner(popen_factory=lambda *_a, **_kw: procs_fail.pop(0))
        res_fail = runner_fail.run_server(
            target=ServerTarget(
                alias="web1",
                sudo_password="pw",
                health_check_cmd="systemctl is-active nginx",
            ),
            on_output=lambda _s: None,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertFalse(res_fail.success)
        self.assertIs(res_fail.health_ok, False)
        self.assertIn("Health check failed", res_fail.error_message)

    def test_db_v20_migrations_and_secret_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v20_legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE servers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    alias TEXT NOT NULL UNIQUE,
                    sudo_password_enc BLOB NOT NULL DEFAULT X'',
                    distro TEXT NOT NULL DEFAULT 'auto',
                    group_name TEXT NOT NULL DEFAULT 'General',
                    autoremove INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    last_run_at TEXT NOT NULL DEFAULT '',
                    last_status TEXT NOT NULL DEFAULT '',
                    last_updates INTEGER NOT NULL DEFAULT 0,
                    last_reboot_required INTEGER NOT NULL DEFAULT 0,
                    last_reboot_packages TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.commit()
            conn.close()

            store = DatabaseStore(db_path)
            pragma_conn = sqlite3.connect(str(db_path))
            cols = {row[1] for row in pragma_conn.execute("PRAGMA table_info(servers)")}
            pragma_conn.close()
            self.assertIn("security_only", cols)
            self.assertIn("health_check_cmd", cols)

            store.add_server(
                "api1",
                "pw",
                security_only=True,
                health_check_cmd="curl -sf http://localhost/health",
            )
            matches = [s for s in store.list_servers(only_enabled=False) if s.alias == "api1"]
            self.assertEqual(len(matches), 1)
            fetched = matches[0]
            self.assertTrue(fetched.security_only)
            self.assertEqual(fetched.health_check_cmd, "curl -sf http://localhost/health")

            secret_url = "https://discord.com/api/webhooks/12345/secret-token"
            store.set_secret_setting("notify_webhook_url", secret_url)
            raw_conn = sqlite3.connect(str(db_path))
            raw_val = raw_conn.execute(
                "SELECT value FROM app_settings WHERE key = 'notify_webhook_url'"
            ).fetchone()[0]
            raw_conn.close()
            self.assertNotIn("secret-token", raw_val)
            self.assertEqual(store.get_secret_setting("notify_webhook_url"), secret_url)

    def test_notifier_validation_webhooks_and_only_on_alert(self) -> None:
        with self.assertRaises(ValueError):
            validate_https_url("http://insecure.example.com/hook")
        with self.assertRaises(ValueError):
            validate_https_url("")

        sent_requests: list[tuple[str, dict]] = []

        def fake_opener(req, timeout=10):
            body = json.loads(req.data.decode("utf-8"))
            sent_requests.append((req.full_url, body))
            return _FakeHttpResponse(status=204)

        ok_discord, _ = send_webhook(
            NotificationConfig(
                webhook_type="discord",
                webhook_url="https://discord.com/api/webhooks/1/abc",
            ),
            "Title",
            "Body",
            opener=fake_opener,
        )
        self.assertTrue(ok_discord)
        self.assertIn("content", sent_requests[-1][1])

        ok_slack, _ = send_webhook(
            NotificationConfig(
                webhook_type="slack",
                webhook_url="https://hooks.slack.com/services/T/B/X",
            ),
            "Title",
            "Body",
            opener=fake_opener,
        )
        self.assertTrue(ok_slack)
        self.assertIn("text", sent_requests[-1][1])

        ok_tg, _ = send_webhook(
            NotificationConfig(
                webhook_type="telegram",
                webhook_url="123456:BOT_TOKEN_XYZ",
                telegram_chat_id="-100999",
            ),
            "Title",
            "Body",
            opener=fake_opener,
        )
        self.assertTrue(ok_tg)
        self.assertEqual(
            sent_requests[-1][0],
            "https://api.telegram.org/bot123456:BOT_TOKEN_XYZ/sendMessage",
        )
        self.assertEqual(sent_requests[-1][1]["chat_id"], "-100999")

        # only_on_alert skips clean runs, sends on failure/reboot
        before_count = len(sent_requests)
        clean_res = [ServerRunResult(alias="web1", success=True, upgraded=True, reboot_required=False)]
        ok_skip, msg_skip = notify_batch_summary(
            NotificationConfig(
                webhook_type="slack",
                webhook_url="https://hooks.slack.com/services/T/B/X",
                only_on_alert=True,
            ),
            clean_res,
            opener=fake_opener,
        )
        self.assertTrue(ok_skip)
        self.assertIn("Skipped", msg_skip)
        self.assertEqual(len(sent_requests), before_count)

        fail_res = [ServerRunResult(alias="web1", success=False, error_message="Timeout")]
        ok_alert, _ = notify_batch_summary(
            NotificationConfig(
                webhook_type="slack",
                webhook_url="https://hooks.slack.com/services/T/B/X",
                only_on_alert=True,
            ),
            fail_res,
            opener=fake_opener,
        )
        self.assertTrue(ok_alert)
        self.assertEqual(len(sent_requests), before_count + 1)

    def test_update_checker_semver_and_failures(self) -> None:
        self.assertGreater(parse_version("v2.1.0"), parse_version("2.0.0"))
        self.assertEqual(parse_version("v2.0.0"), parse_version("2.0.0"))

        newer_payload = json.dumps(
            {
                "tag_name": "v2.1.0",
                "html_url": "https://github.com/el7ossiney/SSH-Server-Updater/releases/tag/v2.1.0",
            }
        ).encode("utf-8")
        found = check_latest_release(
            "2.0.0",
            opener=lambda _req, timeout=5: _FakeHttpResponse(body=newer_payload, status=200),
        )
        self.assertEqual(
            found,
            ("v2.1.0", "https://github.com/el7ossiney/SSH-Server-Updater/releases/tag/v2.1.0"),
        )

        same_found = check_latest_release(
            "2.1.0",
            opener=lambda _req, timeout=5: _FakeHttpResponse(body=newer_payload, status=200),
        )
        self.assertIsNone(same_found)

        bad_url_payload = json.dumps(
            {"tag_name": "v9.9.9", "html_url": "https://evil.example.com/release"}
        ).encode("utf-8")
        self.assertIsNone(
            check_latest_release(
                "2.0.0",
                opener=lambda _req, timeout=5: _FakeHttpResponse(body=bad_url_payload, status=200),
            )
        )

        def fail_opener(_req, timeout=5):
            raise urllib.error.URLError("offline")

        self.assertIsNone(check_latest_release("2.0.0", opener=fail_opener))

    def test_headless_cli_exit_codes_and_logging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cli.db"
            store = DatabaseStore(db_path)

            # Empty DB -> exit code 2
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

            # Failure -> exit code 1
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

    def test_resolve_data_dir_source_frozen_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Source mode without override -> repository root
            with patch.dict(os.environ, {"SSH_UPDATER_DATA_DIR": ""}, clear=False):
                with patch.object(sys, "frozen", False, create=True):
                    self.assertEqual(resolve_data_dir(), Path(__file__).resolve().parent.parent)

            # 2. Explicit environment variable override
            custom_dir = Path(tmp) / "custom-data"
            with patch.dict(os.environ, {"SSH_UPDATER_DATA_DIR": str(custom_dir)}, clear=False):
                self.assertEqual(resolve_data_dir(), custom_dir)

            # 3. Frozen Windows -> %LOCALAPPDATA%/SSH-Server-Updater
            fake_local = Path(tmp) / "LocalAppData"
            with patch.dict(
                os.environ,
                {"SSH_UPDATER_DATA_DIR": "", "LOCALAPPDATA": str(fake_local)},
                clear=False,
            ):
                with patch.object(sys, "frozen", True, create=True), patch.object(
                    sys, "platform", "win32"
                ):
                    self.assertEqual(resolve_data_dir(), fake_local / "SSH-Server-Updater")

            # 4. Frozen macOS -> ~/Library/Application Support/SSH-Server-Updater
            fake_home = Path(tmp) / "mac-home"
            with patch.dict(os.environ, {"SSH_UPDATER_DATA_DIR": ""}, clear=False):
                with patch.object(sys, "frozen", True, create=True), patch.object(
                    sys, "platform", "darwin"
                ), patch.object(Path, "home", return_value=fake_home):
                    self.assertEqual(
                        resolve_data_dir(),
                        fake_home / "Library" / "Application Support" / "SSH-Server-Updater",
                    )

            # 5. Frozen Linux -> $XDG_DATA_HOME/ssh-server-updater
            fake_xdg = Path(tmp) / "xdg-data"
            with patch.dict(
                os.environ,
                {"SSH_UPDATER_DATA_DIR": "", "XDG_DATA_HOME": str(fake_xdg)},
                clear=False,
            ):
                with patch.object(sys, "frozen", True, create=True), patch.object(
                    sys, "platform", "linux"
                ):
                    self.assertEqual(resolve_data_dir(), fake_xdg / "ssh-server-updater")


class TestV21Features(unittest.TestCase):
    def test_pre_update_hook_fail_pass_and_packages_capture(self) -> None:
        # 1. Pre-update hook failure aborts before update command runs
        cmds_fail: list[list[str]] = []

        def fail_factory(cmd, **_kwargs):
            cmds_fail.append(list(cmd))
            return FakePopenProcess(lines=[b"snapshot error\n"], exit_code=2)

        runner_fail = SshAliasRunner(popen_factory=fail_factory)
        res_fail = runner_fail.run_server(
            target=ServerTarget(alias="web1", sudo_password="pw", pre_update_cmd="/usr/local/bin/pre.sh"),
            on_output=lambda _s: None,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertFalse(res_fail.success)
        self.assertIn("Pre-update hook failed", res_fail.error_message)
        self.assertEqual(len(cmds_fail), 1)

        # 2. Pre-update passes and package list lines are captured & saved to DB
        procs_ok = [
            FakePopenProcess(lines=[b"pre ok\n"], exit_code=0),
            FakePopenProcess(
                lines=[
                    b"__STAGE__:UPDATE\n",
                    b"__UPDATES_COUNT__:2\n",
                    b"Inst curl [8.0] (8.1 Ubuntu)\n",
                    b"Inst openssl [3.0] (3.1 Ubuntu)\n",
                    b"__STAGE__:UPGRADE\n",
                    b"__UPGRADED__:2\n",
                    b"__NO_REBOOT__\n",
                ],
                exit_code=0,
            ),
        ]
        runner_ok = SshAliasRunner(popen_factory=lambda *_a, **_kw: procs_ok.pop(0))
        res_ok = runner_ok.run_server(
            target=ServerTarget(alias="web1", sudo_password="pw", pre_update_cmd="echo pre"),
            on_output=lambda _s: None,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertTrue(res_ok.success)
        self.assertEqual(res_ok.packages, ["Inst curl [8.0] (8.1 Ubuntu)", "Inst openssl [3.0] (3.1 Ubuntu)"])

        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseStore(Path(tmp) / "v21.db")
            db.add_server("web1", "pw", pre_update_cmd="echo pre")
            srv = db.list_servers()[0]
            self.assertEqual(srv.pre_update_cmd, "echo pre")
            log_id = db.record_run(
                RunLogEntry(
                    alias="web1",
                    action="update",
                    batch_id="b1",
                    started_at="2026-12-05 20:00:00",
                    finished_at="2026-12-05 20:00:05",
                    duration_sec=5.0,
                    status="upgraded",
                    success=True,
                    updates_found=2,
                    upgraded=True,
                    packages=res_ok.packages,
                )
            )
            fetched = db.get_log_by_id(log_id)
            assert fetched is not None
            self.assertEqual(fetched.packages, res_ok.packages)

    def test_canary_and_stop_on_error_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseStore(Path(tmp) / "batch.db")
            t1 = ServerTarget(alias="canary-node", sudo_password="pw")
            t2 = ServerTarget(alias="prod-1", sudo_password="pw")
            t3 = ServerTarget(alias="prod-2", sudo_password="pw")
            for t in (t1, t2, t3):
                db.add_server(t.alias, t.sudo_password)

            # Canary fails -> remaining 2 never execute
            called_aliases: list[str] = []

            def canary_fail_factory(cmd, **_kwargs):
                alias = cmd[-2]
                called_aliases.append(alias)
                return FakePopenProcess(lines=[b"ssh: connect: Connection refused\n"], exit_code=255)

            res_canary_fail = run_batch(
                targets=[t1, t2, t3],
                db=db,
                runner=SshAliasRunner(popen_factory=canary_fail_factory),
                workers=3,
                canary=True,
            )
            self.assertEqual(len(res_canary_fail), 1)
            self.assertEqual(called_aliases, ["canary-node"])

            # stop_on_error sequentially stops on second server failure
            called_seq: list[str] = []

            def stop_on_err_factory(cmd, **_kwargs):
                alias = cmd[-2]
                called_seq.append(alias)
                if alias == "prod-1":
                    return FakePopenProcess(lines=[b"ssh: connect: Connection refused\n"], exit_code=255)
                return FakePopenProcess(
                    lines=[b"__UPDATES_COUNT__:0\n", b"__NO_UPDATES__\n", b"__NO_REBOOT__\n"],
                    exit_code=0,
                )

            res_stop = run_batch(
                targets=[t1, t2, t3],
                db=db,
                runner=SshAliasRunner(popen_factory=stop_on_err_factory),
                workers=1,
                canary=True,
                stop_on_error=True,
            )
            self.assertEqual(called_seq, ["canary-node", "prod-1"])
            self.assertEqual(len(res_stop), 2)

    def test_rolling_reboot_sequential_and_halt_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseStore(Path(tmp) / "rolling.db")
            s1 = ServerTarget(alias="node1", sudo_password="pw")
            s2 = ServerTarget(alias="node2", sudo_password="pw")
            s3 = ServerTarget(alias="node3", sudo_password="pw")
            for s in (s1, s2, s3):
                db.add_server(s.alias, s.sudo_password)
                db.update_server_last_run(s.alias, "upgraded", 1, True, ["linux-image"], "2026-12-05 20:00:00")

            # node1 reboots & reconnects on 2nd probe; node2 fails reboot -> node3 skipped
            procs = [
                FakePopenProcess(lines=[b"Connection closed\n"], exit_code=255),
                FakePopenProcess(lines=[], exit_code=255),
                FakePopenProcess(lines=[], exit_code=0),
                FakePopenProcess(lines=[b"sudo: 1 incorrect password attempt\n"], exit_code=1),
            ]
            outcomes = run_rolling_reboot(
                targets=[s1, s2, s3],
                db=db,
                runner=SshAliasRunner(popen_factory=lambda *_a, **_kw: procs.pop(0)),
                wait_reconnect=True,
                timeout_sec=10,
                poll_interval=1,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(len(outcomes), 2)
            self.assertTrue(outcomes[0][1])
            self.assertEqual(outcomes[0][0], "node1")
            self.assertFalse(outcomes[1][1])
            self.assertEqual(outcomes[1][0], "node2")
            refreshed_n1 = [s for s in db.list_servers() if s.alias == "node1"][0]
            self.assertFalse(refreshed_n1.last_reboot_required)

    def test_scheduler_validators_and_os_commands(self) -> None:
        with self.assertRaises(ValueError):
            validate_schedule_name("bad name!")
        with self.assertRaises(ValueError):
            validate_time_hhmm("25:99")

        spec = ScheduleSpec(
            name="NightlyCheck",
            cadence="weekly",
            time_hhmm="02:30",
            weekday="MON",
            group="Prod",
            check_only=True,
            canary=True,
            notify=True,
        )
        script_p = Path("/app/main.py")
        parts = build_command_parts(spec, executable="/usr/bin/python3", main_script=script_p)
        self.assertEqual(
            parts,
            ["/usr/bin/python3", str(script_p), "--headless", "--check-only", "--canary", "--notify", "--group", "Prod"],
        )

        win_calls: list[list[str]] = []

        def fake_win_run(cmd, **_kwargs):
            win_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="SUCCESS\n", stderr="")

        ok_w, _ = install_schedule(spec, run_fn=fake_win_run, platform="win32")
        self.assertTrue(ok_w)
        self.assertIn("/SC", win_calls[-1])
        self.assertIn("WEEKLY", win_calls[-1])
        ok_q, _ = query_schedule("NightlyCheck", run_fn=fake_win_run, platform="win32")
        self.assertTrue(ok_q)
        ok_r, _ = remove_schedule("NightlyCheck", run_fn=fake_win_run, platform="win32")
        self.assertTrue(ok_r)

        crontab_state = {"text": "0 1 * * * /usr/bin/other\n"}

        def fake_cron_run(cmd, **kwargs):
            if cmd == ["crontab", "-l"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=crontab_state["text"], stderr="")
            if cmd == ["crontab", "-"]:
                crontab_state["text"] = kwargs.get("input", "")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="err")

        ok_l, _ = install_schedule(spec, run_fn=fake_cron_run, platform="linux")
        self.assertTrue(ok_l)
        self.assertIn("# SSH-SERVER-UPDATER:NightlyCheck", crontab_state["text"])
        ok_ql, _ = query_schedule("NightlyCheck", run_fn=fake_cron_run, platform="linux")
        self.assertTrue(ok_ql)
        ok_rl, _ = remove_schedule("NightlyCheck", run_fn=fake_cron_run, platform="linux")
        self.assertTrue(ok_rl)
        self.assertNotIn("NightlyCheck", crontab_state["text"])
        self.assertIn("/usr/bin/other", crontab_state["text"])

    def test_profile_export_import_excludes_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src_db = DatabaseStore(tmp_dir / "src.db")
            src_db.add_group("Prod")
            src_db.add_server(
                alias="api-prod",
                sudo_password="UltraSecretPassword!",
                distro="debian_ubuntu",
                group_name="Prod",
                autoremove=True,
                security_only=True,
                health_check_cmd="systemctl is-active nginx",
                pre_update_cmd="/opt/backup.sh",
                notes="Critical API",
            )
            save_notification_config(
                src_db,
                NotificationConfig(
                    desktop_enabled=True,
                    webhook_type="discord",
                    webhook_url="https://discord.com/api/webhooks/99/SecretHookToken",
                    only_on_alert=False,
                ),
            )

            profile_file = tmp_dir / "profile.json"
            count = export_profile(src_db, profile_file)
            self.assertEqual(count, 1)
            raw_text = profile_file.read_text(encoding="utf-8")
            self.assertNotIn("UltraSecretPassword!", raw_text)
            self.assertNotIn("SecretHookToken", raw_text)

            dst_db = DatabaseStore(tmp_dir / "dst.db")
            added, updated = import_profile(dst_db, profile_file)
            self.assertEqual((added, updated), (1, 0))
            dst_srv = dst_db.list_servers()[0]
            self.assertEqual(dst_srv.alias, "api-prod")
            self.assertEqual(dst_srv.sudo_password, "")
            self.assertEqual(dst_srv.pre_update_cmd, "/opt/backup.sh")
            self.assertEqual(dst_srv.health_check_cmd, "systemctl is-active nginx")
            self.assertTrue(dst_srv.security_only)

            dst_db.update_server(
                server_id=dst_srv.id,  # type: ignore[arg-type]
                alias="api-prod",
                sudo_password="LocalOnlyPassword",
                enabled=True,
                group_name="Prod",
            )
            added2, updated2 = import_profile(dst_db, profile_file, overwrite_existing=True)
            self.assertEqual((added2, updated2), (0, 1))
            dst_srv_after = dst_db.list_servers()[0]
            self.assertEqual(dst_srv_after.sudo_password, "LocalOnlyPassword")
            self.assertEqual(dst_srv_after.pre_update_cmd, "/opt/backup.sh")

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


class _FakeStreamResponse(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200) -> None:
        super().__init__(body)
        self.status = status
        self.headers = {"Content-Length": str(len(body))}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
        return False


class TestV22Features(unittest.TestCase):
    def test_parse_exclude_packages_and_distro_scripts(self) -> None:
        self.assertEqual(parse_exclude_packages(None), [])
        self.assertEqual(
            parse_exclude_packages("postgresql, docker-ce, postgresql, linux-image-6.8"),
            ["postgresql", "docker-ce", "linux-image-6.8"],
        )
        for bad in ("pkg;rm -rf /", "pkg'quote", "bad space", "*", "../etc"):
            with self.assertRaises(ValueError):
                parse_exclude_packages(bad)

        excludes = ["postgresql", "docker.io"]
        for spec in DISTROS:
            for check_only in (False, True):
                script = build_update_script(
                    spec.key,
                    check_only=check_only,
                    exclude_packages=excludes,
                )
                self.assertNotIn("'", script)
                self.assertNotIn("\n", script)

        deb = build_update_script("debian_ubuntu", exclude_packages=excludes)
        self.assertIn("apt-get install -y --only-upgrade", deb)
        self.assertIn(r"docker\.io", deb)

        rhel = build_update_script("rhel_fedora", exclude_packages=excludes)
        self.assertIn("--exclude=postgresql,docker.io", rhel)

        arch = build_update_script("arch", exclude_packages=excludes)
        self.assertIn("--ignore postgresql,docker.io", arch)

    def test_db_profile_and_runner_exclude_packages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "v22.db"
            # Legacy v2.1 DB without exclude_packages column
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE servers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    alias TEXT NOT NULL UNIQUE,
                    sudo_password_enc BLOB NOT NULL DEFAULT X'',
                    distro TEXT NOT NULL DEFAULT 'auto',
                    group_name TEXT NOT NULL DEFAULT 'General',
                    autoremove INTEGER NOT NULL DEFAULT 0,
                    security_only INTEGER NOT NULL DEFAULT 0,
                    health_check_cmd TEXT NOT NULL DEFAULT '',
                    pre_update_cmd TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    last_run_at TEXT NOT NULL DEFAULT '',
                    last_status TEXT NOT NULL DEFAULT '',
                    last_updates INTEGER NOT NULL DEFAULT 0,
                    last_reboot_required INTEGER NOT NULL DEFAULT 0,
                    last_reboot_packages TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.commit()
            conn.close()

            store = DatabaseStore(db_path)
            pconn = sqlite3.connect(str(db_path))
            cols = {row[1] for row in pconn.execute("PRAGMA table_info(servers)")}
            pconn.close()
            self.assertIn("exclude_packages", cols)

            sid = store.add_server(
                "db-prod",
                "pw",
                distro="debian_ubuntu",
                exclude_packages=["postgresql-16", "redis-server"],
            )
            srv = store.list_servers()[0]
            self.assertEqual(srv.exclude_packages, ["postgresql-16", "redis-server"])

            # Profile roundtrip preserves exclude_packages without secrets
            profile = tmp_dir / "p.json"
            export_profile(store, profile)
            dst = DatabaseStore(tmp_dir / "dst.db")
            import_profile(dst, profile)
            self.assertEqual(dst.list_servers()[0].exclude_packages, ["postgresql-16", "redis-server"])

            # Update server clears exclude_packages cleanly
            store.update_server(sid, "db-prod", None, True, distro="debian_ubuntu", exclude_packages=[])
            self.assertEqual(store.list_servers()[0].exclude_packages, [])

        captured_cmds: list[list[str]] = []

        def fake_popen(cmd, **_kw):
            captured_cmds.append(list(cmd))
            return FakePopenProcess(lines=[b"__UPDATES_COUNT__:0\n", b"__NO_UPDATES__\n", b"__NO_REBOOT__\n"], exit_code=0)

        runner = SshAliasRunner(popen_factory=fake_popen)
        runner.run_server(
            ServerTarget(alias="db-prod", distro="rhel_fedora", exclude_packages=["postgresql"]),
            on_output=lambda _s: None,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertIn("--exclude=postgresql", captured_cmds[0][-1])

    def test_self_updater_release_info_sha256_verification_and_fail_closed(self) -> None:
        binary_bytes = b"MZ-FAKE-SETUP-BINARY-CONTENT-V220" * 10
        expected_sha = hashlib.sha256(binary_bytes).hexdigest()
        sums_bytes = (
            f"{expected_sha}  SSH-Server-Updater-Setup.exe\n"
            f"{'0' * 64} *SSH-Server-Updater-linux\n"
        ).encode("utf-8")

        parsed_sums = parse_sha256sums(sums_bytes.decode("utf-8"))
        self.assertEqual(parsed_sums["SSH-Server-Updater-Setup.exe"], expected_sha)
        self.assertEqual(parsed_sums["SSH-Server-Updater-linux"], "0" * 64)

        api_json = json.dumps(
            {
                "tag_name": "v2.3.0",
                "html_url": "https://github.com/el7ossiney/SSH-Server-Updater/releases/tag/v2.3.0",
                "assets": [
                    {
                        "name": "SSH-Server-Updater-Setup.exe",
                        "browser_download_url": "https://github.com/el7ossiney/SSH-Server-Updater/releases/download/v2.3.0/SSH-Server-Updater-Setup.exe",
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "browser_download_url": "https://objects.githubusercontent.com/github-production-release-asset/SHA256SUMS.txt",
                    },
                ],
            }
        ).encode("utf-8")

        info = check_latest_release_info(
            "2.2.0",
            platform="win32",
            opener=lambda _req, timeout=5: _FakeStreamResponse(api_json),
        )
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.tag, "v2.3.0")
        self.assertEqual(info.asset_name, "SSH-Server-Updater-Setup.exe")
        self.assertTrue(info.checksums_url.startswith("https://objects.githubusercontent.com/"))

        def fake_dl_opener(req, timeout=60):
            if req.full_url.endswith("SHA256SUMS.txt"):
                return _FakeStreamResponse(sums_bytes)
            return _FakeStreamResponse(binary_bytes)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            progress_events: list[tuple[int, int]] = []
            verified = download_and_verify_release(
                info,
                tmp_dir,
                opener=fake_dl_opener,
                on_progress=lambda d, t: progress_events.append((d, t)),
            )
            self.assertTrue(verified.exists())
            self.assertEqual(verified.read_bytes(), binary_bytes)
            self.assertGreater(len(progress_events), 0)
            self.assertFalse((tmp_dir / "SSH-Server-Updater-Setup.exe.part").exists())

            launched: list[list[str]] = []
            launch_windows_installer(verified, popen_factory=lambda cmd: launched.append(list(cmd)))
            self.assertEqual(launched, [[str(verified)]])

            # Tampered binary -> SHA-256 mismatch -> raises ValueError and deletes .part
            bad_dir = tmp_dir / "bad"
            with self.assertRaises(ValueError):
                download_and_verify_release(
                    info,
                    bad_dir,
                    opener=lambda req, timeout=60: _FakeStreamResponse(
                        sums_bytes if req.full_url.endswith("SHA256SUMS.txt") else b"TAMPERED!"
                    ),
                )
            self.assertFalse((bad_dir / "SSH-Server-Updater-Setup.exe").exists())
            self.assertFalse((bad_dir / "SSH-Server-Updater-Setup.exe.part").exists())

            # Untrusted domain rejected fail-closed
            with self.assertRaises(ValueError):
                download_and_verify_release(
                    ReleaseInfo(
                        tag="v2.3.0",
                        html_url="https://github.com/a/b",
                        asset_name="SSH-Server-Updater-Setup.exe",
                        asset_url="https://evil.example.com/setup.exe",
                        checksums_url=info.checksums_url,
                    ),
                    tmp_dir,
                    opener=fake_dl_opener,
                )


class TestV30Features(unittest.TestCase):
    def test_command_snippets_seeding_crud_and_fleet_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseStore(Path(tmp) / "snippets.db")
            defaults = db.list_snippets()
            self.assertGreaterEqual(len(defaults), 4)
            names = [s.name for s in defaults]
            self.assertIn("Uptime & Load", names)

            sid = db.save_snippet("Docker PS", "docker ps --format '{{.Names}}'", use_sudo=True)
            self.assertGreater(sid, 0)
            db.save_snippet("docker ps", "docker ps -a", use_sudo=False)
            updated = [s for s in db.list_snippets() if s.name.lower() == "docker ps"][0]
            self.assertEqual(updated.command, "docker ps -a")
            self.assertFalse(updated.use_sudo)

            db.delete_snippet("docker ps")
            self.assertFalse(any(s.name.lower() == "docker ps" for s in db.list_snippets()))

        # Ad-hoc + Fleet command scrubs sudo_password and aggregates results
        secret_pw = "My$uperSecret99"
        procs = [
            FakePopenProcess(lines=[f"up 10 days {secret_pw}\n".encode("utf-8")], exit_code=0),
            FakePopenProcess(lines=[b"permission denied\n"], exit_code=1),
        ]
        runner = SshAliasRunner(popen_factory=lambda *_a, **_kw: procs.pop(0))
        results = run_fleet_command(
            targets=[
                ServerTarget(alias="web1", sudo_password=secret_pw),
                ServerTarget(alias="db1", sudo_password="pw"),
            ],
            runner=runner,
            command="uptime",
            workers=1,
            use_sudo=True,
        )
        self.assertEqual(len(results), 2)
        self.assertTrue(results[0].success)
        self.assertNotIn(secret_pw, results[0].output)
        self.assertIn("***", results[0].output)
        self.assertFalse(results[1].success)
        self.assertEqual(results[1].exit_code, 1)

    def test_health_snapshot_script_and_sweep(self) -> None:
        probe = build_health_snapshot_script()
        self.assertNotIn("'", probe)
        self.assertNotIn("\n", probe)
        for marker in (
            "__HEALTH_OS__:",
            "__HEALTH_KERNEL__:",
            "__HEALTH_UPTIME__:",
            "__HEALTH_DISK_PCT__:",
            "__HEALTH_DISK_FREE__:",
            "__HEALTH_MEM_PCT__:",
            "__HEALTH_MEM_SUM__:",
            "__HEALTH_LOAD__:",
        ):
            self.assertIn(marker, probe)

        procs = [
            FakePopenProcess(
                lines=[
                    b"__HEALTH_OS__:Ubuntu 24.04.1 LTS\n",
                    b"__HEALTH_KERNEL__:6.8.0-45-generic\n",
                    b"__HEALTH_UPTIME__:up 3 weeks, 2 days\n",
                    b"__HEALTH_DISK_PCT__:42\n",
                    b"__HEALTH_DISK_FREE__:28400MB\n",
                    b"__HEALTH_MEM_PCT__:61\n",
                    b"__HEALTH_MEM_SUM__:2440/4000MB\n",
                    b"__HEALTH_LOAD__:0.15 0.20 0.18\n",
                ],
                exit_code=0,
            ),
            FakePopenProcess(lines=[b"ssh: connect to host db1: Connection timed out\n"], exit_code=255),
        ]
        snaps = run_health_sweep(
            targets=[ServerTarget(alias="web1"), ServerTarget(alias="db1")],
            runner=SshAliasRunner(popen_factory=lambda *_a, **_kw: procs.pop(0)),
            workers=1,
        )
        self.assertEqual(len(snaps), 2)
        s0, s1 = snaps[0], snaps[1]
        self.assertTrue(s0.success)
        self.assertEqual(s0.os_name, "Ubuntu 24.04.1 LTS")
        self.assertEqual(s0.disk_used_pct, 42)
        self.assertEqual(s0.mem_used_pct, 61)
        self.assertEqual(s0.load_avg, "0.15 0.20 0.18")
        self.assertFalse(s1.success)
        self.assertIn("timed out", s1.error_message)

    def test_html_report_generation_and_xss_escaping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db = DatabaseStore(tmp_dir / "html.db")
            db.record_run(
                RunLogEntry(
                    alias="web<script>alert(1)</script>",
                    action="update",
                    batch_id="b99",
                    started_at="2026-12-05 20:00:00",
                    finished_at="2026-12-05 20:00:10",
                    duration_sec=10.0,
                    status="upgraded",
                    success=True,
                    updates_found=1,
                    upgraded=True,
                    packages=["openssl <img src=x onerror=alert(2)>"],
                    output_log="Updated <b>package</b>\n",
                )
            )
            out_html = tmp_dir / "report.html"
            count = db.export_logs_html(out_html)
            self.assertEqual(count, 1)
            html_text = out_html.read_text(encoding="utf-8")
            self.assertIn("<!DOCTYPE html>", html_text)
            self.assertNotIn("<script>alert(1)</script>", html_text)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_text)
            self.assertIn("&lt;img src=x onerror=alert(2)&gt;", html_text)

    def test_maintenance_window_logic_and_cli_enforcement(self) -> None:
        with self.assertRaises(ValueError):
            is_within_window(MaintenanceWindow(enabled=True, start_hhmm="02:00", end_hhmm="02:00"))
        with self.assertRaises(ValueError):
            is_within_window(MaintenanceWindow(enabled=True, days=()))

        # Same-day window (02:00 - 05:00 on SUN)
        win_day = MaintenanceWindow(enabled=True, start_hhmm="02:00", end_hhmm="05:00", days=("SUN",))
        sun_0300 = datetime(2026, 12, 6, 3, 0)  # Sunday
        sun_0600 = datetime(2026, 12, 6, 6, 0)  # Sunday
        mon_0300 = datetime(2026, 12, 7, 3, 0)  # Monday
        self.assertTrue(is_within_window(win_day, now=sun_0300)[0])
        self.assertFalse(is_within_window(win_day, now=sun_0600)[0])
        self.assertFalse(is_within_window(win_day, now=mon_0300)[0])

        # Overnight window crossing midnight (22:00 - 04:00 starting SAT)
        win_night = MaintenanceWindow(enabled=True, start_hhmm="22:00", end_hhmm="04:00", days=("SAT",))
        sat_2300 = datetime(2026, 12, 5, 23, 0)  # Saturday 23:00 -> allowed
        sun_0200 = datetime(2026, 12, 6, 2, 0)   # Sunday 02:00 (started Saturday) -> allowed
        sun_2300 = datetime(2026, 12, 6, 23, 0)  # Sunday 23:00 -> blocked
        self.assertTrue(is_within_window(win_night, now=sat_2300)[0])
        self.assertTrue(is_within_window(win_night, now=sun_0200)[0])
        self.assertFalse(is_within_window(win_night, now=sun_2300)[0])

        # CLI enforces maintenance window (exit 3) and supports --ignore-maintenance & --html-report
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


if __name__ == "__main__":
    unittest.main()
