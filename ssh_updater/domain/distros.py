"""Linux distribution registry and single-line POSIX update/check/test scripts."""

from dataclasses import dataclass


@dataclass(frozen=True)
class DistroSpec:
    """Metadata and script builders for a supported Linux distribution."""

    key: str
    label: str
    short_label: str


_DISK_PREFLIGHT = (
    "set -- $(df -Pk / 2>/dev/null | tail -n 1); "
    "KB=${4:-0}; "
    'case "$KB" in *[!0-9]*|"") KB=0 ;; esac; '
    'if [ "$KB" -gt 0 ] && [ "$KB" -lt 256000 ]; then '
    "MB=$((KB / 1024)); "
    'echo "__LOW_DISK__:/:${MB}MB"; '
    "exit 28; "
    "fi; "
    "if [ -d /boot ]; then "
    "set -- $(df -Pk /boot 2>/dev/null | tail -n 1); "
    "BKB=${4:-0}; "
    'case "$BKB" in *[!0-9]*|"") BKB=0 ;; esac; '
    'if [ "$BKB" -gt 0 ] && [ "$BKB" -lt 51200 ]; then '
    "BMB=$((BKB / 1024)); "
    'echo "__LOW_DISK__:/boot:${BMB}MB"; '
    "exit 28; "
    "fi; "
    "fi"
)


def _upgrade_or_check_block(
    upgrade_cmd: str,
    check_only: bool,
    autoremove: bool,
    autoremove_cmd: str,
) -> str:
    if check_only:
        return 'echo "__CHECK_ONLY__"'
    cleanup_part = f"{autoremove_cmd}; " if (autoremove and autoremove_cmd) else ""
    return (
        f"{_DISK_PREFLIGHT}; "
        'echo "__STAGE__:UPGRADE"; '
        f"{upgrade_cmd}; "
        f"{cleanup_part}"
        'echo "__UPGRADED__:$COUNT"'
    )


def _build_debian_body(check_only: bool, autoremove: bool, security_only: bool) -> str:
    if security_only:
        filter_expr = 'UPGRADABLE=$(LC_ALL=C apt-get -s upgrade </dev/null | grep "^Inst " | grep -i "security" || true); '
        upgrade_cmd = (
            'PKGS=$(printf "%s\\n" "$UPGRADABLE" | while read -r _ pkg _; do printf "%s " "$pkg"; done); '
            "DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get install -y --only-upgrade "
            '-o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold" $PKGS </dev/null'
        )
    else:
        filter_expr = 'UPGRADABLE=$(LC_ALL=C apt-get -s upgrade </dev/null | grep "^Inst " || true); '
        upgrade_cmd = (
            "DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get upgrade -y "
            '-o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold" </dev/null'
        )

    autoremove_cmd = "DEBIAN_FRONTEND=noninteractive apt-get autoremove -y </dev/null"
    action_block = _upgrade_or_check_block(upgrade_cmd, check_only, autoremove, autoremove_cmd)
    return (
        'echo "__DISTRO__:debian_ubuntu"; '
        'echo "__STAGE__:UPDATE"; '
        "DEBIAN_FRONTEND=noninteractive apt-get update </dev/null; "
        f"{filter_expr}"
        'if [ -n "$UPGRADABLE" ]; then '
        r'COUNT=$(printf "%s\n" "$UPGRADABLE" | wc -l | tr -d " "); '
        'echo "__UPDATES_COUNT__:$COUNT"; '
        r'printf "%s\n" "$UPGRADABLE"; '
        f"{action_block}; "
        "else "
        'echo "__UPDATES_COUNT__:0"; '
        'echo "__NO_UPDATES__"; '
        "fi; "
        'echo "__STAGE__:CHECK_REBOOT"; '
        "if [ -f /var/run/reboot-required ]; then "
        'echo "__REBOOT_REQUIRED__"; '
        "if [ -f /var/run/reboot-required.pkgs ]; then "
        'while IFS= read -r pkg || [ -n "$pkg" ]; do '
        'if [ -n "$pkg" ]; then echo "__REBOOT_PKG__:$pkg"; fi; '
        "done < /var/run/reboot-required.pkgs; "
        "fi; "
        "else "
        'echo "__NO_REBOOT__"; '
        "fi"
    )


def _build_dnf_yum_body(
    distro_key: str,
    tool: str,
    upgrade_subcmd: str,
    check_only: bool,
    autoremove: bool,
    security_only: bool,
) -> str:
    sec_flag = "--security " if security_only else ""
    action_block = _upgrade_or_check_block(
        f"{tool} {upgrade_subcmd} {sec_flag}-y </dev/null",
        check_only,
        autoremove,
        f"{tool} autoremove -y </dev/null",
    )
    return (
        f'echo "__DISTRO__:{distro_key}"; '
        'echo "__STAGE__:UPDATE"; '
        "RC=0; "
        f"CHECK_OUT=$(LC_ALL=C {tool} -q {sec_flag}check-update </dev/null 2>&1) || RC=$?; "
        'if [ "$RC" -ne 0 ] && [ "$RC" -ne 100 ]; then '
        r'printf "%s\n" "$CHECK_OUT"; '
        'exit "$RC"; '
        "fi; "
        r'UPGRADABLE=$(printf "%s\n" "$CHECK_OUT" | grep -E "^[A-Za-z0-9._+-]+\.[A-Za-z0-9_]+[[:space:]]+" || true); '
        'if [ "$RC" -eq 100 ] && [ -n "$UPGRADABLE" ]; then '
        r'COUNT=$(printf "%s\n" "$UPGRADABLE" | wc -l | tr -d " "); '
        'echo "__UPDATES_COUNT__:$COUNT"; '
        r'printf "%s\n" "$UPGRADABLE"; '
        f"{action_block}; "
        "else "
        'echo "__UPDATES_COUNT__:0"; '
        'echo "__NO_UPDATES__"; '
        "fi; "
        'echo "__STAGE__:CHECK_REBOOT"; '
        "REB=0; "
        "if command -v needs-restarting >/dev/null 2>&1; then "
        "needs-restarting -r >/dev/null 2>&1 || REB=$?; "
        'if [ "$REB" -eq 1 ]; then echo "__REBOOT_REQUIRED__"; else echo "__NO_REBOOT__"; fi; '
        "elif [ -f /var/run/reboot-required ]; then "
        'echo "__REBOOT_REQUIRED__"; '
        "else "
        'echo "__NO_REBOOT__"; '
        "fi"
    )


def _build_arch_body(check_only: bool, autoremove: bool, _security_only: bool) -> str:
    autoremove_cmd = (
        'ORPHANS=$(pacman -Qdtq </dev/null || true); '
        'if [ -n "$ORPHANS" ]; then pacman -Rns --noconfirm $ORPHANS </dev/null; fi'
    )
    action_block = _upgrade_or_check_block(
        "pacman -Su --noconfirm </dev/null",
        check_only,
        autoremove,
        autoremove_cmd,
    )
    return (
        'echo "__DISTRO__:arch"; '
        'echo "__STAGE__:UPDATE"; '
        "pacman -Sy --noconfirm </dev/null; "
        "UPGRADABLE=$(LC_ALL=C pacman -Qu </dev/null || true); "
        'if [ -n "$UPGRADABLE" ]; then '
        r'COUNT=$(printf "%s\n" "$UPGRADABLE" | wc -l | tr -d " "); '
        'echo "__UPDATES_COUNT__:$COUNT"; '
        r'printf "%s\n" "$UPGRADABLE"; '
        f"{action_block}; "
        "else "
        'echo "__UPDATES_COUNT__:0"; '
        'echo "__NO_UPDATES__"; '
        "fi; "
        'echo "__STAGE__:CHECK_REBOOT"; '
        'if [ ! -d "/lib/modules/$(uname -r)" ]; then '
        'echo "__REBOOT_REQUIRED__"; '
        'echo "__REBOOT_PKG__:kernel"; '
        "else "
        'echo "__NO_REBOOT__"; '
        "fi"
    )


def _build_opensuse_body(check_only: bool, autoremove: bool, security_only: bool) -> str:
    if security_only:
        list_cmd = 'UPGRADABLE=$(LC_ALL=C zypper --non-interactive list-patches --category security </dev/null | grep -i "security" | grep -i "needed" || true); '
        upgrade_cmd = "zypper --non-interactive patch --category security -y </dev/null"
    else:
        list_cmd = r'UPGRADABLE=$(LC_ALL=C zypper --non-interactive list-updates </dev/null | grep -E "^v[[:space:]]*\|" || true); '
        upgrade_cmd = "zypper --non-interactive update -y </dev/null"

    action_block = _upgrade_or_check_block(
        upgrade_cmd,
        check_only,
        autoremove,
        "zypper --non-interactive clean </dev/null",
    )
    return (
        'echo "__DISTRO__:opensuse"; '
        'echo "__STAGE__:UPDATE"; '
        "zypper --non-interactive refresh </dev/null; "
        f"{list_cmd}"
        'if [ -n "$UPGRADABLE" ]; then '
        r'COUNT=$(printf "%s\n" "$UPGRADABLE" | wc -l | tr -d " "); '
        'echo "__UPDATES_COUNT__:$COUNT"; '
        r'printf "%s\n" "$UPGRADABLE"; '
        f"{action_block}; "
        "else "
        'echo "__UPDATES_COUNT__:0"; '
        'echo "__NO_UPDATES__"; '
        "fi; "
        'echo "__STAGE__:CHECK_REBOOT"; '
        "ZRC=0; "
        "zypper --non-interactive needs-rebooting >/dev/null 2>&1 || ZRC=$?; "
        'if [ "$ZRC" -eq 102 ]; then echo "__REBOOT_REQUIRED__"; else echo "__NO_REBOOT__"; fi'
    )


def _build_alpine_body(check_only: bool, autoremove: bool, _security_only: bool) -> str:
    action_block = _upgrade_or_check_block(
        "apk upgrade </dev/null",
        check_only,
        autoremove,
        "apk cache clean </dev/null",
    )
    return (
        'echo "__DISTRO__:alpine"; '
        'echo "__STAGE__:UPDATE"; '
        "apk update </dev/null; "
        'UPGRADABLE=$(LC_ALL=C apk version -l "<" </dev/null | grep " < " || true); '
        'if [ -n "$UPGRADABLE" ]; then '
        r'COUNT=$(printf "%s\n" "$UPGRADABLE" | wc -l | tr -d " "); '
        'echo "__UPDATES_COUNT__:$COUNT"; '
        r'printf "%s\n" "$UPGRADABLE"; '
        f"{action_block}; "
        "else "
        'echo "__UPDATES_COUNT__:0"; '
        'echo "__NO_UPDATES__"; '
        "fi; "
        'echo "__STAGE__:CHECK_REBOOT"; '
        'if [ -f /var/run/reboot-required ] || [ ! -d "/lib/modules/$(uname -r)" ]; then '
        'echo "__REBOOT_REQUIRED__"; '
        "else "
        'echo "__NO_REBOOT__"; '
        "fi"
    )


def _build_auto_script(check_only: bool, autoremove: bool, security_only: bool) -> str:
    return (
        "set -e; "
        f"if command -v apt-get >/dev/null 2>&1; then {_build_debian_body(check_only, autoremove, security_only)}; "
        f"elif command -v dnf >/dev/null 2>&1; then {_build_dnf_yum_body('rhel_fedora', 'dnf', 'upgrade', check_only, autoremove, security_only)}; "
        f"elif command -v yum >/dev/null 2>&1; then {_build_dnf_yum_body('centos_yum', 'yum', 'update', check_only, autoremove, security_only)}; "
        f"elif command -v pacman >/dev/null 2>&1; then {_build_arch_body(check_only, autoremove, security_only)}; "
        f"elif command -v zypper >/dev/null 2>&1; then {_build_opensuse_body(check_only, autoremove, security_only)}; "
        f"elif command -v apk >/dev/null 2>&1; then {_build_alpine_body(check_only, autoremove, security_only)}; "
        'else echo "No supported package manager found (apt-get, dnf, yum, pacman, zypper, apk)." >&2; exit 1; '
        "fi"
    )


DISTROS: tuple[DistroSpec, ...] = (
    DistroSpec(key="auto", label="Auto-detect", short_label="Auto"),
    DistroSpec(key="debian_ubuntu", label="Ubuntu / Debian (apt)", short_label="Ubuntu/Debian"),
    DistroSpec(key="rhel_fedora", label="Fedora / RHEL / Rocky / Alma (dnf)", short_label="RHEL/Fedora"),
    DistroSpec(key="centos_yum", label="CentOS / RHEL Legacy (yum)", short_label="CentOS (yum)"),
    DistroSpec(key="arch", label="Arch Linux / Manjaro (pacman)", short_label="Arch"),
    DistroSpec(key="opensuse", label="openSUSE / SLES (zypper)", short_label="openSUSE"),
    DistroSpec(key="alpine", label="Alpine Linux (apk)", short_label="Alpine"),
)

_DISTRO_BY_KEY = {spec.key: spec for spec in DISTROS}
_DISTRO_BY_LABEL = {spec.label: spec for spec in DISTROS}

_SCRIPT_BUILDERS = {
    "auto": _build_auto_script,
    "debian_ubuntu": lambda check_only, autoremove, sec: f"set -e; {_build_debian_body(check_only, autoremove, sec)}",
    "rhel_fedora": lambda check_only, autoremove, sec: (
        f"set -e; {_build_dnf_yum_body('rhel_fedora', 'dnf', 'upgrade', check_only, autoremove, sec)}"
    ),
    "centos_yum": lambda check_only, autoremove, sec: (
        f"set -e; {_build_dnf_yum_body('centos_yum', 'yum', 'update', check_only, autoremove, sec)}"
    ),
    "arch": lambda check_only, autoremove, sec: f"set -e; {_build_arch_body(check_only, autoremove, sec)}",
    "opensuse": lambda check_only, autoremove, sec: f"set -e; {_build_opensuse_body(check_only, autoremove, sec)}",
    "alpine": lambda check_only, autoremove, sec: f"set -e; {_build_alpine_body(check_only, autoremove, sec)}",
}


def get_distro(key: str) -> DistroSpec:
    """Return a DistroSpec by key, raising ValueError if unknown."""
    normalized = (key or "").strip().lower()
    if normalized not in _DISTRO_BY_KEY:
        raise ValueError(f"Unsupported distribution key: '{key}'.")
    return _DISTRO_BY_KEY[normalized]


def get_distro_by_label(label: str) -> DistroSpec:
    """Return a DistroSpec by UI display label, raising ValueError if unknown."""
    if label not in _DISTRO_BY_LABEL:
        raise ValueError(f"Unsupported distribution label: '{label}'.")
    return _DISTRO_BY_LABEL[label]


def build_update_script(
    distro_key: str,
    check_only: bool = False,
    autoremove: bool = False,
    security_only: bool = False,
) -> str:
    """Return the single-line POSIX sh update or check-only script for the distro key."""
    spec = get_distro(distro_key)
    return _SCRIPT_BUILDERS[spec.key](check_only, autoremove, security_only)


def build_test_connection_script() -> str:
    """Return a single-line POSIX sh probe to verify SSH, sudo, OS, distro, and disk."""
    return (
        "set -e; "
        "if command -v apt-get >/dev/null 2>&1; then D=debian_ubuntu; "
        "elif command -v dnf >/dev/null 2>&1; then D=rhel_fedora; "
        "elif command -v yum >/dev/null 2>&1; then D=centos_yum; "
        "elif command -v pacman >/dev/null 2>&1; then D=arch; "
        "elif command -v zypper >/dev/null 2>&1; then D=opensuse; "
        "elif command -v apk >/dev/null 2>&1; then D=alpine; "
        "else D=unknown; fi; "
        'echo "__DISTRO__:$D"; '
        'PRETTY_NAME=""; '
        "if [ -f /etc/os-release ]; then . /etc/os-release; fi; "
        'echo "__OS__:${PRETTY_NAME:-Linux}"; '
        "set -- $(df -Pk / 2>/dev/null | tail -n 1); "
        "KB=${4:-0}; "
        'case "$KB" in *[!0-9]*|"") KB=0 ;; esac; '
        "MB=$((KB / 1024)); "
        'echo "__DISK_FREE__:${MB}MB"'
    )


def list_distro_labels() -> list[str]:
    """Return ordered UI display labels for all supported distributions."""
    return [spec.label for spec in DISTROS]
