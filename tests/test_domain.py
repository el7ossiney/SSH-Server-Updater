"""Unit tests for domain rules, distro scripts, .env loader, and SSH config parser."""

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
from ssh_updater.infrastructure.env_loader import load_targets, normalize_alias_key, parse_env_file
from ssh_updater.infrastructure.ssh_config_parser import parse_ssh_config_hosts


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


if __name__ == "__main__":
    unittest.main()
