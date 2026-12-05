"""Unit tests for SQLite persistence, DPAPI secrets, notifier, scheduler, profiles, and self-updater."""

import csv
from datetime import datetime, timedelta, timezone
import hashlib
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_helpers import (  # noqa: E402
    FakeHttpResponse,
    FakePopenProcess,
    FakeStreamResponse,
    ROOT_DIR,
    install_ci_secret_mocks,
    uninstall_ci_secret_mocks,
)

from ssh_updater import resolve_data_dir  # noqa: E402
from ssh_updater.domain.models import RunLogEntry, ServerHealthSnapshot, ServerRunResult, ServerTarget  # noqa: E402
import ssh_updater.infrastructure.db_store as db_store_module  # noqa: E402
from ssh_updater.infrastructure.db_store import DatabaseStore  # noqa: E402
from ssh_updater.infrastructure.log_exporters import export_logs_csv, sanitize_csv_cell  # noqa: E402
from ssh_updater.infrastructure.notifier import (  # noqa: E402
    NotificationConfig,
    _HttpsOnlyRedirectHandler,
    load_notification_config,
    notify_batch_summary,
    notify_health_summary,
    save_notification_config,
    send_smtp_email,
    send_webhook,
    validate_https_url,
)
from ssh_updater.infrastructure.profile_io import export_profile, import_profile  # noqa: E402
from ssh_updater.infrastructure.scheduler import (  # noqa: E402
    DEFAULT_HEALTH_TASK_NAME,
    ScheduleSpec,
    build_command_parts,
    install_schedule,
    query_schedule,
    remove_schedule,
    validate_schedule_group,
    validate_schedule_name,
    validate_time_hhmm,
)
from ssh_updater.infrastructure.scp_runner import (  # noqa: E402
    ScpTransferRunner,
    validate_remote_path,
)
import ssh_updater.infrastructure.secret_box as secret_box_module  # noqa: E402
from ssh_updater.infrastructure.secret_box import protect_secret, unprotect_secret  # noqa: E402
from ssh_updater.infrastructure.ssh_runner import SshAliasRunner  # noqa: E402
from ssh_updater.infrastructure.ssl_checker import (  # noqa: E402
    SslCertResult,
    check_tls_endpoint,
    parse_letsencrypt_probe_entries,
    parse_tls_endpoints,
    summarize_ssl_results,
)
from ssh_updater.infrastructure.terminal_launcher import (  # noqa: E402
    build_terminal_command,
    open_ssh_terminal,
    validate_ssh_alias,
)
from ssh_updater.infrastructure.update_checker import (  # noqa: E402
    ReleaseInfo,
    _TrustedAssetRedirectHandler,
    check_latest_release,
    check_latest_release_info,
    download_and_verify_release,
    launch_windows_installer,
    parse_sha256sums,
    parse_version,
)


def setUpModule() -> None:
    install_ci_secret_mocks()


def tearDownModule() -> None:
    uninstall_ci_secret_mocks()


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

            store.update_server(id1, "web1", sudo_password=None, enabled=True, notes="Updated note")
            after_preserve = store.list_servers()[0]
            self.assertEqual(after_preserve.sudo_password, "pw-one")
            self.assertEqual(after_preserve.notes, "Updated note")

            store.update_server(id2, "db1", sudo_password="new-db-pw", enabled=True, notes="")
            db1 = [s for s in store.list_servers() if s.alias == "db1"][0]
            self.assertEqual(db1.sudo_password, "new-db-pw")
            self.assertTrue(db1.enabled)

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

            run_id = store.record_run(
                RunLogEntry(
                    alias="fedora1",
                    action="update",
                    batch_id="b-diff",
                    started_at="2026-12-05 23:00:00",
                    finished_at="2026-12-05 23:00:10",
                    duration_sec=10.0,
                    status="upgraded",
                    success=True,
                    updates_found=1,
                    upgraded=True,
                    packages=["nginx.x86_64 1.24.0-1.el9 -> 1.26.0-1.el9 appstream"],
                    distro="rhel_fedora",
                )
            )
            fetched_run = store.get_log_by_id(run_id)
            assert fetched_run is not None
            self.assertEqual(fetched_run.distro, "rhel_fedora")

    def test_health_logs_history_deltas_and_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseStore(Path(tmp) / "hlogs.db")
            now = datetime.now()
            old_ts = (now - timedelta(days=45)).strftime("%Y-%m-%d %H:%M:%S")
            d2_ts = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
            now_ts = now.strftime("%Y-%m-%d %H:%M:%S")

            db.record_health_snapshot(
                ServerHealthSnapshot(
                    alias="web1",
                    success=True,
                    disk_used_pct=30,
                    mem_used_pct=40,
                    checked_at=old_ts,
                )
            )
            db.record_health_snapshot(
                ServerHealthSnapshot(
                    alias="web1",
                    success=True,
                    disk_used_pct=42,
                    mem_used_pct=50,
                    checked_at=d2_ts,
                )
            )
            db.record_health_snapshot(
                ServerHealthSnapshot(
                    alias="web1",
                    success=True,
                    disk_used_pct=48,
                    mem_used_pct=47,
                    checked_at=now_ts,
                )
            )

            history = db.list_health_history("web1", limit=10)
            self.assertEqual(len(history), 3)
            self.assertEqual(history[0].disk_used_pct, 48)

            deltas = db.get_health_deltas(days=7)
            self.assertEqual(deltas["web1"], (6, -3))

            deleted = db.prune_health_logs_older_than(30)
            self.assertEqual(deleted, 1)
            self.assertEqual(len(db.list_health_history("web1", limit=10)), 2)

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

    def test_db_profile_and_runner_exclude_packages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "v22.db"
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

            profile = tmp_dir / "p.json"
            export_profile(store, profile)
            dst = DatabaseStore(tmp_dir / "dst.db")
            import_profile(dst, profile)
            self.assertEqual(dst.list_servers()[0].exclude_packages, ["postgresql-16", "redis-server"])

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


class TestInfrastructureServices(unittest.TestCase):
    def test_notifier_validation_webhooks_and_only_on_alert(self) -> None:
        with self.assertRaises(ValueError):
            validate_https_url("http://insecure.example.com/hook")
        with self.assertRaises(ValueError):
            validate_https_url("")

        sent_requests: list[tuple[str, dict]] = []

        def fake_opener(req, timeout=10):
            body = json.loads(req.data.decode("utf-8"))
            sent_requests.append((req.full_url, body))
            return FakeHttpResponse(status=204)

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

        ok_h_skip, msg_h_skip = notify_health_summary(
            NotificationConfig(
                webhook_type="slack",
                webhook_url="https://hooks.slack.com/services/T/B/X",
                only_on_alert=True,
            ),
            [ServerHealthSnapshot(alias="web1", success=True, disk_used_pct=40, mem_used_pct=50)],
            opener=fake_opener,
        )
        self.assertTrue(ok_h_skip)
        self.assertIn("Skipped", msg_h_skip)
        self.assertEqual(len(sent_requests), before_count + 1)

        ok_h_alert, _ = notify_health_summary(
            NotificationConfig(
                webhook_type="discord",
                webhook_url="https://discord.com/api/webhooks/1/abc",
                only_on_alert=True,
            ),
            [
                ServerHealthSnapshot(alias="web1", success=True, disk_used_pct=88, mem_used_pct=40),
                ServerHealthSnapshot(alias="db1", success=False, error_message="Timeout"),
            ],
            opener=fake_opener,
        )
        self.assertTrue(ok_h_alert)
        self.assertEqual(len(sent_requests), before_count + 2)
        self.assertIn("Disk 88%", sent_requests[-1][1]["content"])
        self.assertIn("Offline", sent_requests[-1][1]["content"])

        with tempfile.TemporaryDirectory() as tmp:
            dedup_db = DatabaseStore(Path(tmp) / "dedup.db")
            cfg = NotificationConfig(
                webhook_type="discord",
                webhook_url="https://discord.com/api/webhooks/1/abc",
                only_on_alert=True,
            )
            t0 = datetime(2026, 12, 5, 10, 0, 0)
            warn_s = [ServerHealthSnapshot(alias="api1", success=True, disk_used_pct=88, mem_used_pct=40)]
            ok1, _ = notify_health_summary(cfg, warn_s, opener=fake_opener, db=dedup_db, now=t0)
            self.assertTrue(ok1)
            after_first = len(sent_requests)

            ok2, msg2 = notify_health_summary(
                cfg, warn_s, opener=fake_opener, db=dedup_db, now=t0 + timedelta(minutes=15)
            )
            self.assertTrue(ok2)
            self.assertIn("cooldown", msg2)
            self.assertEqual(len(sent_requests), after_first)

            ok3, _ = notify_health_summary(
                cfg,
                [ServerHealthSnapshot(alias="api1", success=True, disk_used_pct=40, mem_used_pct=40)],
                opener=fake_opener,
                db=dedup_db,
                now=t0 + timedelta(minutes=20),
            )
            self.assertTrue(ok3)
            self.assertEqual(len(sent_requests), after_first + 1)
            self.assertIn("Recovered: api1", sent_requests[-1][1]["content"])

        # Custom JSON webhook
        ok_custom, _ = send_webhook(
            NotificationConfig(
                webhook_type="custom_webhook",
                webhook_url="https://n8n.example.com/webhook/ssh-updater",
            ),
            "Custom Title",
            "Custom Body",
            opener=fake_opener,
        )
        self.assertTrue(ok_custom)
        self.assertEqual(sent_requests[-1][1]["title"], "Custom Title")
        self.assertEqual(sent_requests[-1][1]["message"], "Custom Body")

        # SMTP email delivery + DB encrypted password round-trip
        smtp_events: list[tuple[str, object]] = []

        class FakeSmtp:
            def __init__(self, host, port, timeout=10) -> None:
                smtp_events.append(("connect", (host, port, timeout)))

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def starttls(self) -> None:
                smtp_events.append(("starttls", True))

            def login(self, user, password) -> None:
                smtp_events.append(("login", (user, password)))

            def send_message(self, msg) -> None:
                smtp_events.append(("send_message", (msg["Subject"], msg["To"])))

        smtp_cfg = NotificationConfig(
            webhook_type="smtp",
            smtp_host="smtp.example.com",
            smtp_port=587,
            smtp_user="alerts@example.com",
            smtp_password="SmtpSecretPassword!",
            smtp_from="alerts@example.com",
            smtp_to="ops@example.com, admin@example.com",
            smtp_use_tls=True,
        )
        ok_smtp, msg_smtp = send_smtp_email(smtp_cfg, "Alert Title", "Alert Body", smtp_factory=FakeSmtp)
        self.assertTrue(ok_smtp)
        self.assertIn("2 recipient", msg_smtp)
        self.assertEqual(smtp_events[0], ("connect", ("smtp.example.com", 587, 10)))
        self.assertEqual(smtp_events[1], ("starttls", True))
        self.assertEqual(smtp_events[2], ("login", ("alerts@example.com", "SmtpSecretPassword!")))
        self.assertEqual(smtp_events[3], ("send_message", ("Alert Title", "ops@example.com, admin@example.com")))

        ok_bad_smtp, _ = send_smtp_email(NotificationConfig(webhook_type="smtp", smtp_host=""), "T", "B")
        self.assertFalse(ok_bad_smtp)

        with tempfile.TemporaryDirectory() as tmp:
            smtp_db = DatabaseStore(Path(tmp) / "smtp.db")
            save_notification_config(smtp_db, smtp_cfg)
            loaded_smtp = load_notification_config(smtp_db)
            self.assertEqual(loaded_smtp.webhook_type, "smtp")
            self.assertEqual(loaded_smtp.smtp_host, "smtp.example.com")
            self.assertEqual(loaded_smtp.smtp_password, "SmtpSecretPassword!")
            self.assertEqual(loaded_smtp.smtp_to, "ops@example.com, admin@example.com")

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

    def test_terminal_launcher_validation_and_commands(self) -> None:
        self.assertEqual(validate_ssh_alias("prod-web.01"), "prod-web.01")
        for bad in ("", "   ", "-oProxyCommand=id", "web1;rm -rf /", "web1 $(id)", "bad'alias"):
            with self.assertRaises(ValueError):
                validate_ssh_alias(bad)

        win_wt = build_terminal_command(
            "web1",
            platform="win32",
            which_fn=lambda n: r"C:\Apps\wt.exe" if n == "wt.exe" else None,
        )
        self.assertEqual(win_wt, [r"C:\Apps\wt.exe", "new-tab", "ssh", "--", "web1"])

        win_ps = build_terminal_command(
            "web1",
            platform="win32",
            which_fn=lambda n: r"C:\PS\powershell.exe" if n == "powershell.exe" else None,
        )
        self.assertEqual(win_ps[0], r"C:\PS\powershell.exe")
        self.assertIn("ssh -- 'web1'", win_ps[-1])

        win_cmd = build_terminal_command("web1", platform="win32", which_fn=lambda _n: None)
        self.assertEqual(win_cmd, ["cmd.exe", "/k", "ssh", "--", "web1"])

        mac_cmd = build_terminal_command("web1", platform="darwin")
        self.assertEqual(mac_cmd[0], "osascript")
        self.assertEqual(mac_cmd[-1], "web1")

        linux_cmd = build_terminal_command(
            "web1",
            platform="linux",
            which_fn=lambda n: "/usr/bin/gnome-terminal" if n == "gnome-terminal" else None,
        )
        self.assertEqual(linux_cmd, ["/usr/bin/gnome-terminal", "--", "ssh", "--", "web1"])

        with self.assertRaises(RuntimeError):
            build_terminal_command("web1", platform="linux", which_fn=lambda _n: None)

        spawned: list[list[str]] = []
        ok, msg = open_ssh_terminal(
            "web1",
            popen_factory=lambda cmd, **_kw: spawned.append(list(cmd)),
            platform="win32",
            which_fn=lambda _n: None,
        )
        self.assertTrue(ok)
        self.assertIn("web1", msg)
        self.assertEqual(spawned[0], ["cmd.exe", "/k", "ssh", "--", "web1"])

        ok_bad, _ = open_ssh_terminal("-bad", popen_factory=lambda *_a, **_kw: None)
        self.assertFalse(ok_bad)

        health_spec = ScheduleSpec(
            name=DEFAULT_HEALTH_TASK_NAME,
            cadence="hourly",
            time_hhmm="00:00",
            group="Prod",
            notify=True,
            health_check=True,
            check_only=True,
            canary=True,
        )
        h_script = Path("/app/main.py")
        h_parts = build_command_parts(health_spec, executable="/usr/bin/python3", main_script=h_script)
        self.assertEqual(
            h_parts,
            ["/usr/bin/python3", str(h_script), "--headless", "--health-check", "--notify", "--group", "Prod"],
        )

    def test_ssl_checker_parsing_and_tls_endpoints_persistence(self) -> None:
        self.assertEqual(
            parse_tls_endpoints("https://Example.COM/path, api.site.com:8443, example.com:443"),
            ["example.com", "api.site.com:8443"],
        )
        for bad in ("ftp://bad.com", "bad host", "site.com:99999", "site.com:abc"):
            with self.assertRaises(ValueError):
                parse_tls_endpoints(bad)

        ref_now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        res_warn = check_tls_endpoint(
            "api.example.com",
            now=ref_now,
            connector=lambda _h, _p, _t: {
                "notAfter": "Dec 15 12:00:00 2026 GMT",
                "subject": ((("commonName", "api.example.com"),),),
                "issuer": ((("commonName", "R10"),),),
            },
        )
        self.assertTrue(res_warn.success)
        self.assertEqual(res_warn.days_remaining, 10)
        self.assertEqual(res_warn.expires_at, "2026-12-15")
        self.assertEqual(res_warn.subject, "api.example.com")

        res_exp = check_tls_endpoint(
            "old.example.com",
            now=ref_now,
            connector=lambda _h, _p, _t: {"notAfter": "Dec 01 12:00:00 2026 GMT"},
        )
        self.assertTrue(res_exp.success)
        self.assertEqual(res_exp.days_remaining, -4)

        def fail_conn(_h, _p, _t):
            raise OSError("timed out")

        res_err = check_tls_endpoint("down.example.com", now=ref_now, connector=fail_conn)
        self.assertFalse(res_err.success)
        self.assertIn("timed out", res_err.error_message)

        le_results = parse_letsencrypt_probe_entries(
            ["blog.example.com|Jan 20 12:00:00 2027 GMT", "badline"],
            now=ref_now,
        )
        self.assertEqual(len(le_results), 1)
        self.assertGreater(le_results[0].days_remaining or 0, 40)

        min_d, summary = summarize_ssl_results([res_warn, le_results[0]])
        self.assertEqual(min_d, 10)
        self.assertEqual(summary, "10d (api.example.com)")

        min_exp, summary_exp = summarize_ssl_results([res_exp, res_warn])
        self.assertEqual(min_exp, -4)
        self.assertEqual(summary_exp, "EXPIRED (old.example.com)")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db = DatabaseStore(tmp_dir / "ssl.db")
            db.add_server(
                "web-ssl",
                "pw",
                tls_endpoints=["example.com", "api.example.com:8443"],
            )
            srv = db.list_servers()[0]
            self.assertEqual(srv.tls_endpoints, ["example.com", "api.example.com:8443"])

            prof = tmp_dir / "ssl_profile.json"
            export_profile(db, prof)
            db2 = DatabaseStore(tmp_dir / "ssl2.db")
            import_profile(db2, prof)
            self.assertEqual(db2.list_servers()[0].tls_endpoints, ["example.com", "api.example.com:8443"])

    def test_scp_runner_validation_push_pull_and_batch(self) -> None:
        self.assertEqual(validate_remote_path("/tmp/deploy.sh"), "/tmp/deploy.sh")
        for bad in ("", "   ", "-oProxyCommand=id", "/tmp/a;rm -rf /", "/tmp/$(id)", "/tmp/'bad'"):
            with self.assertRaises(ValueError):
                validate_remote_path(bad)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            local_src = tmp_dir / "app.conf"
            local_src.write_text("worker=4\n", encoding="utf-8")

            captured_cmds: list[list[str]] = []

            def ok_factory(cmd, **_kw):
                captured_cmds.append(list(cmd))
                return FakePopenProcess(lines=[], exit_code=0)

            runner = ScpTransferRunner(popen_factory=ok_factory, connect_timeout=20)
            push_cmd = runner.build_scp_command("web1", local_src, "/etc/app.conf", direction="push")
            self.assertEqual(push_cmd[0], "scp")
            self.assertIn("ConnectTimeout=20", push_cmd)
            self.assertEqual(push_cmd[-2:], [str(local_src), "web1:/etc/app.conf"])

            batch_res = runner.push_file_batch(
                [ServerTarget(alias="web1"), ServerTarget(alias="web2")],
                local_src,
                "/tmp/app.conf",
                workers=2,
            )
            self.assertEqual(len(batch_res), 2)
            self.assertTrue(all(r.success for r in batch_res))

            pull_dst = tmp_dir / "nested" / "syslog"
            pull_res = runner.pull_file(
                ServerTarget(alias="web1"),
                "/var/log/syslog",
                pull_dst,
                threading.Event(),
            )
            self.assertTrue(pull_res.success)
            self.assertEqual(captured_cmds[-1][-2:], ["web1:/var/log/syslog", str(pull_dst)])

            missing_res = runner.push_file(
                ServerTarget(alias="web1"),
                tmp_dir / "does-not-exist.txt",
                "/tmp/x",
                threading.Event(),
            )
            self.assertFalse(missing_res.success)
            self.assertIn("not found", missing_res.error_message)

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

    def test_resolve_data_dir_source_frozen_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"SSH_UPDATER_DATA_DIR": ""}, clear=False):
                with patch.object(sys, "frozen", False, create=True):
                    self.assertEqual(resolve_data_dir(), ROOT_DIR)

            custom_dir = Path(tmp) / "custom-data"
            with patch.dict(os.environ, {"SSH_UPDATER_DATA_DIR": str(custom_dir)}, clear=False):
                self.assertEqual(resolve_data_dir(), custom_dir)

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

            fake_home = Path(tmp) / "mac-home"
            with patch.dict(os.environ, {"SSH_UPDATER_DATA_DIR": ""}, clear=False):
                with patch.object(sys, "frozen", True, create=True), patch.object(
                    sys, "platform", "darwin"
                ), patch.object(Path, "home", return_value=fake_home):
                    self.assertEqual(
                        resolve_data_dir(),
                        fake_home / "Library" / "Application Support" / "SSH-Server-Updater",
                    )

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


class TestUpdateChecker(unittest.TestCase):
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
            opener=lambda _req, timeout=5: FakeHttpResponse(body=newer_payload, status=200),
        )
        self.assertEqual(
            found,
            ("v2.1.0", "https://github.com/el7ossiney/SSH-Server-Updater/releases/tag/v2.1.0"),
        )

        same_found = check_latest_release(
            "2.1.0",
            opener=lambda _req, timeout=5: FakeHttpResponse(body=newer_payload, status=200),
        )
        self.assertIsNone(same_found)

        bad_url_payload = json.dumps(
            {"tag_name": "v9.9.9", "html_url": "https://evil.example.com/release"}
        ).encode("utf-8")
        self.assertIsNone(
            check_latest_release(
                "2.0.0",
                opener=lambda _req, timeout=5: FakeHttpResponse(body=bad_url_payload, status=200),
            )
        )

        def fail_opener(_req, timeout=5):
            raise urllib.error.URLError("offline")

        self.assertIsNone(check_latest_release("2.0.0", opener=fail_opener))

    def test_update_checker_etag_conditional_304(self) -> None:
        etag_cache: dict[str, str] = {}
        seen_if_none_match: list[str | None] = []
        call_idx = 0

        def fake_opener(req, timeout=5):
            nonlocal call_idx
            call_idx += 1
            seen_if_none_match.append(req.headers.get("If-none-match"))
            if call_idx == 1:
                body = json.dumps(
                    {
                        "tag_name": "v3.0.1",
                        "html_url": "https://github.com/el7ossiney/SSH-Server-Updater/releases/tag/v3.0.1",
                    }
                ).encode("utf-8")
                return FakeHttpResponse(body=body, status=200, headers={"ETag": '"etag-v301"'})
            if call_idx == 2:
                raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", None, None)
            body2 = json.dumps(
                {
                    "tag_name": "v3.1.0",
                    "html_url": "https://github.com/el7ossiney/SSH-Server-Updater/releases/tag/v3.1.0",
                }
            ).encode("utf-8")
            return FakeHttpResponse(body=body2, status=200, headers={"ETag": '"etag-v310"'})

        r1 = check_latest_release_info("3.0.1", opener=fake_opener, etag_cache=etag_cache)
        self.assertIsNone(r1)  # 3.0.1 == current, but ETag was cached
        self.assertEqual(etag_cache.get("etag"), '"etag-v301"')

        r2 = check_latest_release_info("3.0.1", opener=fake_opener, etag_cache=etag_cache)
        self.assertIsNone(r2)
        self.assertEqual(seen_if_none_match[1], '"etag-v301"')

        r3 = check_latest_release_info("3.0.1", opener=fake_opener, etag_cache=etag_cache)
        self.assertIsNotNone(r3)
        assert r3 is not None
        self.assertEqual(r3.tag, "v3.1.0")
        self.assertEqual(etag_cache.get("etag"), '"etag-v310"')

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
            opener=lambda _req, timeout=5: FakeStreamResponse(api_json),
        )
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.tag, "v2.3.0")
        self.assertEqual(info.asset_name, "SSH-Server-Updater-Setup.exe")
        self.assertTrue(info.checksums_url.startswith("https://objects.githubusercontent.com/"))

        def fake_dl_opener(req, timeout=60):
            if req.full_url.endswith("SHA256SUMS.txt"):
                return FakeStreamResponse(sums_bytes)
            return FakeStreamResponse(binary_bytes)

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

            bad_dir = tmp_dir / "bad"
            with self.assertRaises(ValueError):
                download_and_verify_release(
                    info,
                    bad_dir,
                    opener=lambda req, timeout=60: FakeStreamResponse(
                        sums_bytes if req.full_url.endswith("SHA256SUMS.txt") else b"TAMPERED!"
                    ),
                )
            self.assertFalse((bad_dir / "SSH-Server-Updater-Setup.exe").exists())
            self.assertFalse((bad_dir / "SSH-Server-Updater-Setup.exe.part").exists())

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

    def test_security_scheduler_rejects_group_injection(self) -> None:
        self.assertEqual(validate_schedule_group(""), "")
        self.assertEqual(validate_schedule_group("All Groups"), "")
        self.assertEqual(validate_schedule_group("VIP Clients"), "VIP Clients")
        self.assertEqual(validate_schedule_group("الإنتاج-1"), "الإنتاج-1")

        for bad_group in (
            "Prod\n* * * * * id",
            "Prod\rid",
            "%PATH%",
            "Prod; rm -rf /",
            "Prod\x00null",
        ):
            with self.assertRaises(ValueError):
                validate_schedule_group(bad_group)
            with self.assertRaises(ValueError):
                build_command_parts(ScheduleSpec(group=bad_group))

    def test_security_update_checker_repo_and_redirect_validation(self) -> None:
        for bad_repo in ("../evil", "a/b/c", "owner/repo?foo=1", "bad repo/name"):
            with self.assertRaises(ValueError):
                check_latest_release_info("3.0.1", repo=bad_repo)

        handler = _TrustedAssetRedirectHandler()
        req = urllib.request.Request("https://github.com/el7ossiney/SSH-Server-Updater/releases/download/v3.0.1/app.exe")
        allowed_req = handler.redirect_request(
            req,
            None,
            302,
            "Found",
            {},
            "https://objects.githubusercontent.com/github-production-release-asset/app.exe",
        )
        self.assertIsNotNone(allowed_req)

        for bad_redirect in (
            "http://objects.githubusercontent.com/app.exe",
            "https://evil.example.com/app.exe",
            "https://github.com/app.exe\r\nX-Injected: 1",
        ):
            with self.assertRaises(ValueError):
                handler.redirect_request(req, None, 302, "Found", {}, bad_redirect)

    def test_security_notifier_crlf_redirect_and_smtp_secret_scrub(self) -> None:
        for bad_url in (
            "https://hooks.slack.com/services/T/B/X\r\nX-Evil: 1",
            "https://hooks.slack.com/services/T/B/X\n",
            "https://hooks.slack.com/with space",
        ):
            with self.assertRaises(ValueError):
                validate_https_url(bad_url)

        handler = _HttpsOnlyRedirectHandler()
        req = urllib.request.Request("https://hooks.slack.com/services/T/B/X")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://insecure.example.com/hook")

        class FailingSmtp:
            def __init__(self, _host: str, _port: int, timeout: int = 10) -> None:
                self.timeout = timeout

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def starttls(self) -> None:
                pass

            def login(self, _user: str, password: str) -> None:
                raise RuntimeError(f"535 auth failed for password={password}")

            def send_message(self, _msg) -> None:
                pass

        ok, msg = send_smtp_email(
            NotificationConfig(
                webhook_type="smtp",
                smtp_host="smtp.example.com",
                smtp_port=587,
                smtp_user="alerts@example.com",
                smtp_password="S3cr3tSmtpPassword!",
                smtp_from="alerts@example.com",
                smtp_to="ops@example.com",
                smtp_use_tls=True,
            ),
            "Alert",
            "Body",
            smtp_factory=FailingSmtp,
        )
        self.assertFalse(ok)
        self.assertNotIn("S3cr3tSmtpPassword!", msg)
        self.assertIn("***", msg)

    def test_security_macos_keychain_uses_stdin_not_argv(self) -> None:
        captured: list[tuple[list[str], str | None]] = []

        def fake_run(cmd, input=None, **_kwargs):
            captured.append((list(cmd), input))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch.object(secret_box_module.subprocess, "run", side_effect=fake_run):
            blob = secret_box_module._macos_protect("top-secret-pw")

        self.assertTrue(blob.startswith(secret_box_module.KEYCHAIN_PREFIX))
        self.assertEqual(len(captured), 1)
        cmd, stdin_text = captured[0]
        self.assertEqual(cmd, ["security", "-i"])
        self.assertNotIn("top-secret-pw", " ".join(cmd))
        assert stdin_text is not None
        self.assertIn("add-generic-password", stdin_text)
        self.assertIn("top-secret-pw".encode("utf-8").hex(), stdin_text)

    def test_security_scp_and_ssh_runner_guards(self) -> None:
        for bad_remote in ("/etc/*.conf", "/tmp/a>out", "/tmp/a\tfile", "/tmp/a\\b", "/tmp/{x,y}"):
            with self.assertRaises(ValueError):
                validate_remote_path(bad_remote)

        scp_runner = ScpTransferRunner()
        cmd = scp_runner.build_scp_command("web1", Path("foo:bar.txt"), "/tmp/foo.txt", direction="push")
        self.assertEqual(cmd[-2], "./foo:bar.txt")

        with self.assertRaises(ValueError):
            SshAliasRunner._wrap_remote_command("echo 'breakout'", "", shell_wrap=True)

        ssh_runner = SshAliasRunner()
        for bad_alias in ("-oProxyCommand=calc", "web1\nid", "web 1"):
            with self.assertRaises(ValueError):
                ssh_runner._build_ssh_command(bad_alias, "uptime")

    def test_security_csv_formula_injection_neutralized(self) -> None:
        self.assertEqual(sanitize_csv_cell("=CMD|'/C calc'!A0"), "'=CMD|'/C calc'!A0")
        self.assertEqual(sanitize_csv_cell("+1+1"), "'+1+1")
        self.assertEqual(sanitize_csv_cell("-2+3"), "'-2+3")
        self.assertEqual(sanitize_csv_cell("@SUM(A1:A2)"), "'@SUM(A1:A2)")
        self.assertEqual(sanitize_csv_cell("  =1+1"), "'  =1+1")
        self.assertEqual(sanitize_csv_cell("prod-api"), "prod-api")
        self.assertEqual(sanitize_csv_cell(-1), -1)

        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "safe.csv"
            export_logs_csv(
                [
                    RunLogEntry(
                        id=1,
                        batch_id="b1",
                        alias="=HYPERLINK(\"https://evil.example\")",
                        action="update",
                        started_at="2026-12-05 23:00:00",
                        finished_at="2026-12-05 23:00:05",
                        duration_sec=5.0,
                        status="failed",
                        success=False,
                        updates_found=-1,
                        error_message="@SUM(1,2)",
                        output_log="+cmd",
                    )
                ],
                csv_path,
            )
            with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.reader(handle))
        self.assertEqual(rows[1][2], "'=HYPERLINK(\"https://evil.example\")")
        self.assertEqual(rows[1][9], "-1")
        self.assertEqual(rows[1][13], "'@SUM(1,2)")
        self.assertEqual(rows[1][14], "'+cmd")


if __name__ == "__main__":
    unittest.main()
