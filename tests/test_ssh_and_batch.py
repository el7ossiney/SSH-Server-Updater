"""Unit tests for SSH alias runner and batch orchestration workflows."""

from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_helpers import (  # noqa: E402
    FakePopenProcess,
    FakeStdin,
    install_ci_secret_mocks,
    uninstall_ci_secret_mocks,
)

from ssh_updater.application.batch_runner import (  # noqa: E402
    run_batch,
    run_fleet_command,
    run_health_sweep,
    run_rolling_reboot,
)
from ssh_updater.domain.distros import build_health_snapshot_script  # noqa: E402
from ssh_updater.domain.models import RunLogEntry, ServerTarget  # noqa: E402
from ssh_updater.infrastructure.db_store import DatabaseStore  # noqa: E402
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner  # noqa: E402
from ssh_updater.infrastructure.ssl_checker import SslCertResult  # noqa: E402


def setUpModule() -> None:
    install_ci_secret_mocks()


def tearDownModule() -> None:
    uninstall_ci_secret_mocks()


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
        proc_ok = FakePopenProcess(lines=[], exit_code=0)
        runner_ok = SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_ok)
        ok0, msg0 = runner_ok.reboot_server(
            ServerTarget(alias="web1", sudo_password="pw"),
            on_output=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertTrue(ok0)
        self.assertIn("Reboot initiated", msg0)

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
        runner_idle.terminate_active()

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
        runner.terminate_active()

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

    def test_runner_health_check_pass_and_fail(self) -> None:
        captured_cmds: list[list[str]] = []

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

    def test_pre_update_hook_fail_pass_and_packages_capture(self) -> None:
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

    def test_transient_retry_behavior_and_fail_fast(self) -> None:
        captured_cmds: list[list[str]] = []
        procs_retry = [
            FakePopenProcess(lines=[b"ssh: connect to host web1: Connection timed out\n"], exit_code=255),
            FakePopenProcess(lines=[b"__STAGE__:UPDATE\n__NO_UPDATES__\n__NO_REBOOT__\n"], exit_code=0),
        ]

        def retry_factory(cmd, **_kwargs):
            captured_cmds.append(list(cmd))
            return procs_retry.pop(0)

        runner = SshAliasRunner(
            popen_factory=retry_factory,
            connect_timeout=22,
            max_retries=1,
            retry_delay_sec=0.5,
            server_alive_interval=40,
        )
        outputs: list[str] = []
        res = runner.run_server(
            ServerTarget(alias="web1", sudo_password="pw"),
            on_output=outputs.append,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertTrue(res.success)
        self.assertEqual(len(captured_cmds), 2)
        self.assertIn("ConnectTimeout=22", captured_cmds[0])
        self.assertIn("ServerAliveInterval=40", captured_cmds[0])
        self.assertIn("[RETRY]", "".join(outputs))

        # Auth failure must fail fast without retrying
        auth_calls = 0

        def auth_factory(*_a, **_kw):
            nonlocal auth_calls
            auth_calls += 1
            return FakePopenProcess(lines=[b"Permission denied (publickey).\n"], exit_code=255)

        auth_runner = SshAliasRunner(popen_factory=auth_factory, max_retries=2, retry_delay_sec=0.5)
        res_auth = auth_runner.run_server(
            ServerTarget(alias="web1", sudo_password="pw"),
            on_output=lambda _s: None,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertFalse(res_auth.success)
        self.assertEqual(auth_calls, 1)

        # Must NOT retry once __STAGE__:UPGRADE has started
        upgrade_calls = 0

        def post_upgrade_factory(*_a, **_kw):
            nonlocal upgrade_calls
            upgrade_calls += 1
            return FakePopenProcess(
                lines=[
                    b"__STAGE__:UPDATE\n",
                    b"__UPDATES_COUNT__:1\n",
                    b"__STAGE__:UPGRADE\n",
                    b"Connection reset by peer\n",
                ],
                exit_code=255,
            )

        upg_runner = SshAliasRunner(popen_factory=post_upgrade_factory, max_retries=2, retry_delay_sec=0.5)
        res_upg = upg_runner.run_server(
            ServerTarget(alias="web1", sudo_password="pw"),
            on_output=lambda _s: None,
            on_stage=lambda _s: None,
            cancel_event=threading.Event(),
        )
        self.assertFalse(res_upg.success)
        self.assertEqual(upgrade_calls, 1)

    def test_services_inspect_logs_and_restart(self) -> None:
        procs = [
            FakePopenProcess(
                lines=[
                    b"__SVC__:nginx|active|running\n",
                    b"__SVC__:postgresql|inactive|dead\n",
                    b"__FAILED_UNIT__:postgresql.service|failed|failed\n",
                ],
                exit_code=0,
            ),
            FakePopenProcess(lines=[b"Dec 05 22:00:00 web1 nginx[1]: started\n"], exit_code=0),
            FakePopenProcess(lines=[b"active\n"], exit_code=0),
        ]
        runner = SshAliasRunner(popen_factory=lambda *_a, **_kw: procs.pop(0))
        target = ServerTarget(alias="web1", sudo_password="secret-pw")

        snap = runner.inspect_services(target, threading.Event())
        self.assertTrue(snap.success)
        self.assertEqual([s.name for s in snap.services], ["nginx", "postgresql"])
        self.assertEqual(snap.failed_units, ["postgresql.service"])

        ok_logs, logs_text = runner.fetch_service_logs(target, "nginx", threading.Event(), lines=50)
        self.assertTrue(ok_logs)
        self.assertIn("nginx[1]: started", logs_text)

        ok_restart, msg_restart = runner.restart_service(target, "nginx", threading.Event())
        self.assertTrue(ok_restart)
        self.assertIn("restarted successfully", msg_restart)

        ok_bad, msg_bad = runner.restart_service(target, "nginx; rm -rf /", threading.Event())
        self.assertFalse(ok_bad)
        self.assertIn("Invalid service name", msg_bad)

    def test_docker_inspect_logs_and_restart(self) -> None:
        procs = [
            FakePopenProcess(
                lines=[b"__DOCKER__:a1b2|web|nginx:latest|running|Up 2 hours (healthy)\n"],
                exit_code=0,
            ),
            FakePopenProcess(lines=[b"GET /health 200\n"], exit_code=0),
            FakePopenProcess(lines=[b"web\n"], exit_code=0),
        ]
        runner = SshAliasRunner(popen_factory=lambda *_a, **_kw: procs.pop(0))
        target = ServerTarget(alias="web1", sudo_password="pw")

        snap = runner.inspect_docker(target, threading.Event())
        self.assertTrue(snap.success)
        self.assertEqual(len(snap.containers), 1)
        self.assertEqual(snap.containers[0].name, "web")

        ok_logs, logs_text = runner.fetch_docker_logs(target, "web", threading.Event(), lines=50)
        self.assertTrue(ok_logs)
        self.assertIn("GET /health 200", logs_text)

        ok_restart, msg_restart = runner.restart_docker_container(target, "web", threading.Event())
        self.assertTrue(ok_restart)
        self.assertIn("restarted successfully", msg_restart)

        ok_bad, msg_bad = runner.restart_docker_container(target, "web; id", threading.Event())
        self.assertFalse(ok_bad)
        self.assertIn("Invalid container name", msg_bad)


class TestBatchRunner(unittest.TestCase):
    def test_canary_and_stop_on_error_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseStore(Path(tmp) / "batch.db")
            t1 = ServerTarget(alias="canary-node", sudo_password="pw")
            t2 = ServerTarget(alias="prod-1", sudo_password="pw")
            t3 = ServerTarget(alias="prod-2", sudo_password="pw")
            for t in (t1, t2, t3):
                db.add_server(t.alias, t.sudo_password)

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

        proc_tls = FakePopenProcess(
            lines=[
                b"__HEALTH_OS__:Ubuntu 24.04\n",
                b"__HEALTH_DISK_PCT__:30\n",
                b"__HEALTH_MEM_PCT__:40\n",
            ],
            exit_code=0,
        )
        tls_snaps = run_health_sweep(
            targets=[ServerTarget(alias="web-tls", tls_endpoints=["site.example.com"])],
            runner=SshAliasRunner(popen_factory=lambda *_a, **_kw: proc_tls),
            workers=1,
            ssl_checker_fn=lambda ep: SslCertResult(endpoint=ep, success=True, days_remaining=9),
        )
        self.assertEqual(tls_snaps[0].ssl_min_days, 9)
        self.assertEqual(tls_snaps[0].ssl_summary, "9d (site.example.com)")


if __name__ == "__main__":
    unittest.main()
