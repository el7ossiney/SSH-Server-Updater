"""Unit tests for env_loader and SshAliasRunner."""

from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db_store import DatabaseStore
from env_loader import load_targets, normalize_alias_key, parse_env_file
from models import RunLogEntry, ServerTarget
from secret_box import protect_secret, unprotect_secret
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


if __name__ == "__main__":
    unittest.main()
