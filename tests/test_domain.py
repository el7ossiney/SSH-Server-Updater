"""Unit tests for domain rules, distro scripts, .env loader, and SSH config parser."""

from datetime import datetime, timedelta
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_helpers  # noqa: E402,F401

from ssh_updater.domain.distros import (
    DISTROS,
    build_test_connection_script,
    build_update_script,
    get_distro,
    get_distro_by_label,
    list_distro_labels,
    parse_exclude_packages,
)
from ssh_updater.domain.docker import (
    build_docker_inspect_script,
    build_docker_logs_script,
    build_docker_restart_script,
    parse_docker_output,
    validate_container_name,
)
from ssh_updater.domain.health import (
    HealthThresholds,
    classify_health_snapshot,
    filter_deduplicated_health_alerts,
    is_health_alert,
    load_health_thresholds,
    save_health_thresholds,
    snapshot_alert_reasons,
    validate_health_thresholds,
)
from ssh_updater.domain.models import ServerHealthSnapshot
from ssh_updater.domain.package_diff import (
    build_rollback_hint,
    format_package_diffs,
    parse_package_line,
)
from ssh_updater.domain.security_audit import (
    build_security_audit_script,
    parse_security_audit_output,
)
from ssh_updater.domain.services import (
    build_service_logs_script,
    build_service_restart_script,
    build_services_inspect_script,
    parse_services_output,
    validate_service_name,
)
from ssh_updater.domain.ssh_config import (
    SshRuntimeSettings,
    load_ssh_runtime_settings,
    save_ssh_runtime_settings,
    validate_ssh_runtime_settings,
)
from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.infrastructure.env_loader import load_targets, normalize_alias_key, parse_env_file
from ssh_updater.infrastructure.ssh_config_parser import (
    format_endpoint_summary,
    parse_ssh_config_hosts,
)
from ssh_updater.infrastructure.ssh_parsers import is_transient_network_error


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

            sub_cfg.write_text(
                "\n".join(
                    [
                        "Include ../config",
                        "Host prod-api prod-db !prod-excluded *.internal",
                        "  HostName 10.20.30.40",
                        "  User deploy",
                        "  Port 2222",
                        "  ProxyJump bastion-eu",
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
            self.assertEqual(hosts[0].port, "2222")
            self.assertEqual(hosts[0].proxy_jump, "bastion-eu")
            self.assertEqual(format_endpoint_summary(hosts[0]), "deploy@10.20.30.40:2222 via bastion-eu")
            self.assertEqual(hosts[2].hostname, "192.168.1.10")
            self.assertEqual(hosts[2].user, "ubuntu")


class TestDistrosDomain(unittest.TestCase):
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

        dry_auto = build_update_script("debian_ubuntu", check_only=True, autoremove=True)
        self.assertNotIn("apt-get upgrade", dry_auto)
        self.assertNotIn("apt-get autoremove", dry_auto)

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

    def test_ssh_runtime_settings_validation_db_roundtrip_and_transient_errors(self) -> None:
        norm = validate_ssh_runtime_settings(
            SshRuntimeSettings(connect_timeout=25, max_retries=2, retry_delay_sec=1.5, server_alive_interval=45)
        )
        self.assertEqual(norm.connect_timeout, 25)
        self.assertEqual(norm.max_retries, 2)

        for bad in (
            SshRuntimeSettings(connect_timeout=2),
            SshRuntimeSettings(connect_timeout=90),
            SshRuntimeSettings(max_retries=-1),
            SshRuntimeSettings(max_retries=5),
            SshRuntimeSettings(retry_delay_sec=0.1),
            SshRuntimeSettings(server_alive_interval=300),
        ):
            with self.assertRaises(ValueError):
                validate_ssh_runtime_settings(bad)

        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseStore(Path(tmp) / "ssh_cfg.db")
            defaults = load_ssh_runtime_settings(db)
            self.assertEqual(defaults.connect_timeout, 15)
            self.assertEqual(defaults.max_retries, 1)
            save_ssh_runtime_settings(db, norm)
            loaded = load_ssh_runtime_settings(db)
            self.assertEqual(loaded, norm)

        self.assertTrue(is_transient_network_error("ssh: connect to host x: Connection timed out", 255))
        self.assertTrue(is_transient_network_error("", 255))
        self.assertFalse(is_transient_network_error("Permission denied (publickey).", 255))
        self.assertFalse(is_transient_network_error("sudo: 1 incorrect password attempt", 1))
        self.assertFalse(is_transient_network_error("Host key verification failed.", 255))

    def test_health_classification_and_alert_reasons(self) -> None:
        healthy = ServerHealthSnapshot(alias="web1", success=True, disk_used_pct=45, mem_used_pct=60)
        self.assertEqual(classify_health_snapshot(healthy), ("Healthy", "healthy"))
        self.assertFalse(is_health_alert(healthy))
        self.assertEqual(snapshot_alert_reasons(healthy), [])

        warn = ServerHealthSnapshot(alias="web2", success=True, disk_used_pct=88, mem_used_pct=50)
        self.assertEqual(classify_health_snapshot(warn), ("Warning", "warning"))
        self.assertTrue(is_health_alert(warn))
        self.assertEqual(snapshot_alert_reasons(warn), ["Disk 88%"])

        crit = ServerHealthSnapshot(alias="db1", success=True, disk_used_pct=70, mem_used_pct=96)
        self.assertEqual(classify_health_snapshot(crit), ("Critical", "critical"))
        self.assertTrue(is_health_alert(crit))
        self.assertEqual(snapshot_alert_reasons(crit), ["RAM 96%"])

        offline = ServerHealthSnapshot(alias="db2", success=False, error_message="Connection timed out")
        self.assertEqual(classify_health_snapshot(offline), ("Offline", "offline"))
        self.assertTrue(is_health_alert(offline))
        self.assertIn("Offline", snapshot_alert_reasons(offline)[0])

    def test_services_validation_scripts_and_parser(self) -> None:
        self.assertEqual(validate_service_name("nginx"), "nginx")
        self.assertEqual(validate_service_name("redis-server@1.service"), "redis-server@1.service")
        for bad in ("", "nginx; reboot", "../etc", "foo bar", "-bad", "svc`id`"):
            with self.assertRaises(ValueError):
                validate_service_name(bad)

        inspect_script = build_services_inspect_script(("nginx", "docker"))
        self.assertNotIn("'", inspect_script)
        self.assertNotIn("\n", inspect_script)
        self.assertIn("systemctl show", inspect_script)

        self.assertIn("journalctl -u nginx -n 50", build_service_logs_script("nginx", 50))
        self.assertIn("systemctl restart docker", build_service_restart_script("docker"))

        snap = parse_services_output(
            "web1",
            "\n".join(
                [
                    "__SVC__:nginx|active|running",
                    "__SVC__:docker|failed|failed",
                    "__FAILED_UNIT__:docker.service|failed|failed",
                ]
            ),
            exit_code=0,
        )
        self.assertTrue(snap.success)
        self.assertTrue(snap.systemd_available)
        self.assertEqual(len(snap.services), 2)
        self.assertTrue(snap.services[1].is_failed)
        self.assertEqual(snap.failed_units, ["docker.service"])

        alpine_snap = parse_services_output("alpine1", "__NO_SYSTEMD__\n", exit_code=0)
        self.assertTrue(alpine_snap.success)
        self.assertFalse(alpine_snap.systemd_available)
        self.assertEqual(alpine_snap.services, [])

        ssl_warn = ServerHealthSnapshot(
            alias="ssl1", success=True, disk_used_pct=20, mem_used_pct=30, ssl_min_days=10, ssl_summary="10d (a.com)"
        )
        self.assertEqual(classify_health_snapshot(ssl_warn), ("Warning", "warning"))
        self.assertIn("SSL expires in 10d", snapshot_alert_reasons(ssl_warn))

        ssl_crit = ServerHealthSnapshot(
            alias="ssl2", success=True, disk_used_pct=20, mem_used_pct=30, ssl_min_days=2, ssl_summary="2d (b.com)"
        )
        self.assertEqual(classify_health_snapshot(ssl_crit), ("Critical", "critical"))

    def test_health_thresholds_validation_and_deduplication(self) -> None:
        custom = validate_health_thresholds(
            HealthThresholds(
                disk_warn_pct=80,
                disk_crit_pct=92,
                mem_warn_pct=85,
                mem_crit_pct=96,
                ssl_warn_days=21,
                ssl_crit_days=5,
                alert_cooldown_min=30,
            )
        )
        for bad in (
            HealthThresholds(disk_warn_pct=95, disk_crit_pct=90),
            HealthThresholds(mem_warn_pct=30, mem_crit_pct=95),
            HealthThresholds(ssl_warn_days=10, ssl_crit_days=14),
            HealthThresholds(alert_cooldown_min=2000),
        ):
            with self.assertRaises(ValueError):
                validate_health_thresholds(bad)

        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseStore(Path(tmp) / "ht.db")
            save_health_thresholds(db, custom)
            self.assertEqual(load_health_thresholds(db), custom)

        t0 = datetime(2026, 12, 5, 12, 0, 0)
        warn_snap = ServerHealthSnapshot(alias="web1", success=True, disk_used_pct=82, mem_used_pct=50)
        alerts1, rec1, states1 = filter_deduplicated_health_alerts([warn_snap], {}, custom, now=t0)
        self.assertEqual([s.alias for s in alerts1], ["web1"])
        self.assertEqual(rec1, [])

        # Within 30 min cooldown -> suppressed
        alerts2, rec2, states2 = filter_deduplicated_health_alerts(
            [warn_snap], states1, custom, now=t0 + timedelta(minutes=10)
        )
        self.assertEqual(alerts2, [])
        self.assertEqual(rec2, [])

        # Escalation warning -> critical -> notifies immediately
        crit_snap = ServerHealthSnapshot(alias="web1", success=True, disk_used_pct=93, mem_used_pct=50)
        alerts3, _, states3 = filter_deduplicated_health_alerts(
            [crit_snap], states2, custom, now=t0 + timedelta(minutes=15)
        )
        self.assertEqual([s.alias for s in alerts3], ["web1"])

        # Cooldown elapsed -> notifies again
        alerts4, _, states4 = filter_deduplicated_health_alerts(
            [crit_snap], states3, custom, now=t0 + timedelta(minutes=50)
        )
        self.assertEqual([s.alias for s in alerts4], ["web1"])

        # Back to healthy -> triggers recovered
        ok_snap = ServerHealthSnapshot(alias="web1", success=True, disk_used_pct=40, mem_used_pct=40)
        alerts5, rec5, states5 = filter_deduplicated_health_alerts(
            [ok_snap], states4, custom, now=t0 + timedelta(minutes=60)
        )
        self.assertEqual(alerts5, [])
        self.assertEqual([s.alias for s in rec5], ["web1"])
        self.assertEqual(states5["web1"], ("healthy", ""))

    def test_docker_validation_scripts_and_parser(self) -> None:
        self.assertEqual(validate_container_name("api_gateway-1.0"), "api_gateway-1.0")
        for bad in ("", "web; rm -rf /", "-flag", "../etc", "bad name"):
            with self.assertRaises(ValueError):
                validate_container_name(bad)

        inspect_script = build_docker_inspect_script()
        self.assertNotIn("'", inspect_script)
        self.assertNotIn("\n", inspect_script)
        self.assertIn("docker ps -a", inspect_script)
        self.assertIn("docker logs --tail 50 api", build_docker_logs_script("api", 50))
        self.assertEqual(build_docker_restart_script("api"), "docker restart api")

        snap = parse_docker_output(
            "web1",
            "__DOCKER__:abc123|nginx|nginx:1.27|running|Up 3 days (healthy)\n"
            "__DOCKER__:def456|worker|app:latest|exited|Exited (1) 2 hours ago\n",
            exit_code=0,
        )
        self.assertTrue(snap.success)
        self.assertTrue(snap.docker_available)
        self.assertEqual(len(snap.containers), 2)
        self.assertEqual(snap.containers[0].name, "nginx")
        self.assertEqual(snap.containers[1].state, "exited")

        no_docker = parse_docker_output("db1", "__NO_DOCKER__\n", exit_code=0)
        self.assertTrue(no_docker.success)
        self.assertFalse(no_docker.docker_available)

    def test_security_audit_script_and_risk_classification(self) -> None:
        script = build_security_audit_script()
        self.assertNotIn("'", script)
        self.assertNotIn("\n", script)
        for marker in ("__AUDIT_FW__:", "__AUDIT_PORTS__:", "__AUDIT_SSHD_ROOT__:", "__AUDIT_F2B__:"):
            self.assertIn(marker, script)

        high = parse_security_audit_output(
            "web1",
            "\n".join(
                [
                    "__AUDIT_FW__:inactive",
                    "__AUDIT_PORTS__:22,80,443",
                    "__AUDIT_SSHD_ROOT__:yes",
                    "__AUDIT_SSHD_PASS__:yes",
                    "__AUDIT_F2B__:inactive",
                    "__AUDIT_FAILED_LOGINS__:42",
                ]
            ),
            exit_code=0,
            checked_at="2026-12-05 23:00:00",
        )
        self.assertTrue(high.success)
        self.assertEqual(high.risk_level, "high")
        self.assertIn("PermitRootLogin=yes", high.findings)
        self.assertEqual(high.open_ports, ["22", "80", "443"])

        low = parse_security_audit_output(
            "web2",
            "\n".join(
                [
                    "__AUDIT_FW__:active",
                    "__AUDIT_PORTS__:22,443",
                    "__AUDIT_SSHD_ROOT__:no",
                    "__AUDIT_SSHD_PASS__:no",
                    "__AUDIT_F2B__:active",
                    "__AUDIT_FAILED_LOGINS__:1",
                ]
            ),
            exit_code=0,
            checked_at="2026-12-05 23:00:00",
        )
        self.assertTrue(low.success)
        self.assertEqual(low.risk_level, "low")
        self.assertEqual(low.findings, [])

    def test_package_diff_parsing_and_rollback_hints(self) -> None:
        apt = parse_package_line("Inst curl [8.0.1-1] (8.5.0-2 Ubuntu:24.04/noble [amd64])", "debian_ubuntu")
        self.assertIsNotNone(apt)
        assert apt is not None
        self.assertEqual(apt.format_line(), "curl: 8.0.1-1 -> 8.5.0-2")

        dnf_enriched = parse_package_line("nginx.x86_64 1.24.0-1.el9 -> 1.26.0-1.el9 appstream", "rhel_fedora")
        assert dnf_enriched is not None
        self.assertEqual(dnf_enriched.format_line(), "nginx: 1.24.0-1.el9 -> 1.26.0-1.el9")

        dnf_legacy = parse_package_line("nginx.x86_64 1.26.0-1.el9 appstream", "rhel_fedora")
        assert dnf_legacy is not None
        self.assertEqual(dnf_legacy.format_line(), "nginx -> 1.26.0-1.el9")

        arch = parse_package_line("openssl 3.3.1-1 -> 3.4.0-1", "arch")
        assert arch is not None
        self.assertEqual(arch.format_line(), "openssl: 3.3.1-1 -> 3.4.0-1")

        suse = parse_package_line("v | repo-oss | git | 2.43.0 | 2.44.0 | x86_64", "opensuse")
        assert suse is not None
        self.assertEqual(suse.format_line(), "git: 2.43.0 -> 2.44.0")

        alpine = parse_package_line("musl-1.2.4-r2 < 1.2.5-r0", "alpine")
        assert alpine is not None
        self.assertEqual(alpine.format_line(), "musl: 1.2.4-r2 -> 1.2.5-r0")

        norm = parse_package_line("curl: 8.0.1-1 -> 8.5.0-2")
        assert norm is not None
        self.assertEqual(norm.old_version, "8.0.1-1")

        formatted = format_package_diffs(
            ["Inst curl [8.0.1-1] (8.5.0-2 Ubuntu)", "unparseable raw line"],
            "debian_ubuntu",
        )
        self.assertEqual(formatted, ["curl: 8.0.1-1 -> 8.5.0-2", "unparseable raw line"])

        deb_hint = build_rollback_hint("debian_ubuntu", ["Inst curl [8.0.1-1] (8.5.0-2 Ubuntu)"])
        self.assertIn("apt-get install -y --allow-downgrades curl=8.0.1-1", deb_hint)

        rhel_hint = build_rollback_hint("rhel_fedora", ["nginx.x86_64 1.24.0-1.el9 -> 1.26.0-1.el9 appstream"])
        self.assertIn("dnf history undo last -y", rhel_hint)
        self.assertIn("dnf downgrade -y nginx-1.24.0-1.el9", rhel_hint)

        arch_hint = build_rollback_hint("arch", ["openssl 3.3.1-1 -> 3.4.0-1"])
        self.assertIn("pacman -U /var/cache/pacman/pkg/openssl-3.3.1-1-*.pkg.tar.*", arch_hint)

        suse_hint = build_rollback_hint("opensuse", ["v | repo | git | 2.43.0 | 2.44.0 | x86_64"])
        self.assertIn("zypper install --oldpackage -y git=2.43.0", suse_hint)

        apk_hint = build_rollback_hint("alpine", ["musl-1.2.4-r2 < 1.2.5-r0"])
        self.assertIn("apk add musl=1.2.4-r2", apk_hint)

        self.assertEqual(build_rollback_hint("", []), "")


if __name__ == "__main__":
    unittest.main()
