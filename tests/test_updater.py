"""Unit tests for env_loader and SshAliasRunner."""

from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db_store import DatabaseStore
from distros import (
    DISTROS,
    build_test_connection_script,
    build_update_script,
    get_distro,
    get_distro_by_label,
    list_distro_labels,
)
from env_loader import load_targets, normalize_alias_key, parse_env_file
from models import RunLogEntry, ServerTarget
from secret_box import protect_secret, unprotect_secret
from ssh_config_parser import parse_ssh_config_hosts
from ssh_runner import SshAliasRunner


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
                ("legacy-web", sqlite3.Binary(protect_secret("oldpw")), "2026-12-05 17:00:00"),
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
                ("old-box", sqlite3.Binary(protect_secret("pw")), "debian_ubuntu", "2026-12-05 17:00:00"),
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


if __name__ == "__main__":
    unittest.main()
