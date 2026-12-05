"""Linux distribution registry and single-line POSIX update/check/test scripts."""

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class DistroSpec:
    """Metadata and script builders for a supported Linux distribution."""

    key: str
    label: str
    short_label: str


_VALID_PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+:@_-]{0,127}$")


def parse_exclude_packages(raw: str | list[str] | None) -> list[str]:
    """Validate and deduplicate excluded package names (strict allowlist, shell-safe)."""
    if raw is None:
        return []
    tokens = [part.strip() for part in raw.split(",")] if isinstance(raw, str) else [str(part).strip() for part in raw]
    result: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if not token:
            continue
        if not _VALID_PKG_RE.match(token):
            raise ValueError(
                f"Invalid package name '{token}'. Use letters, digits, or . + : @ _ - only."
            )
        if token not in seen:
            seen.add(token)
            result.append(token)
    return result


def _regex_alt(packages: list[str]) -> str:
    return "|".join(re.escape(pkg) for pkg in packages)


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


def _build_debian_body(
    check_only: bool,
    autoremove: bool,
    security_only: bool,
    excludes: list[str],
) -> str:
    excl_pipe = f' | grep -Ev "^Inst ({_regex_alt(excludes)}) "' if excludes else ""
    sec_pipe = ' | grep -i "security"' if security_only else ""
    filter_expr = (
        f'UPGRADABLE=$(LC_ALL=C apt-get -s upgrade </dev/null | grep "^Inst "{excl_pipe}{sec_pipe} || true); '
    )
    if security_only or excludes:
        upgrade_cmd = (
            'PKGS=$(printf "%s\\n" "$UPGRADABLE" | while read -r _ pkg _; do printf "%s " "$pkg"; done); '
            "DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get install -y --only-upgrade "
            '-o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold" $PKGS </dev/null'
        )
    else:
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
    excludes: list[str],
) -> str:
    sec_flag = "--security " if security_only else ""
    excl_flag = f"--exclude={','.join(excludes)} " if excludes else ""
    action_block = _upgrade_or_check_block(
        f"{tool} {upgrade_subcmd} {sec_flag}{excl_flag}-y </dev/null",
        check_only,
        autoremove,
        f"{tool} autoremove -y </dev/null",
    )
    return (
        f'echo "__DISTRO__:{distro_key}"; '
        'echo "__STAGE__:UPDATE"; '
        "RC=0; "
        f"CHECK_OUT=$(LC_ALL=C {tool} -q {sec_flag}{excl_flag}check-update </dev/null 2>&1) || RC=$?; "
        'if [ "$RC" -ne 0 ] && [ "$RC" -ne 100 ]; then '
        r'printf "%s\n" "$CHECK_OUT"; '
        'exit "$RC"; '
        "fi; "
        r'UPGRADABLE=$(printf "%s\n" "$CHECK_OUT" | grep -E "^[A-Za-z0-9._+-]+\.[A-Za-z0-9_]+[[:space:]]+" || true); '
        'if [ "$RC" -eq 100 ] && [ -n "$UPGRADABLE" ]; then '
        r'COUNT=$(printf "%s\n" "$UPGRADABLE" | wc -l | tr -d " "); '
        'echo "__UPDATES_COUNT__:$COUNT"; '
        r'printf "%s\n" "$UPGRADABLE" | while read -r p v r _rest; do '
        'n=${p%.*}; ov=""; '
        'if command -v rpm >/dev/null 2>&1; then ov=$(rpm -q --qf "%{VERSION}-%{RELEASE}" "$n" 2>/dev/null) || ov=""; fi; '
        r'if [ -n "$ov" ]; then printf "%s %s -> %s %s\n" "$p" "$ov" "$v" "$r"; '
        r'else printf "%s %s %s\n" "$p" "$v" "$r"; fi; '
        "done; "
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


def _build_arch_body(
    check_only: bool,
    autoremove: bool,
    _security_only: bool,
    excludes: list[str],
) -> str:
    autoremove_cmd = (
        'ORPHANS=$(pacman -Qdtq </dev/null || true); '
        'if [ -n "$ORPHANS" ]; then pacman -Rns --noconfirm $ORPHANS </dev/null; fi'
    )
    excl_pipe = f' | grep -Ev "^({_regex_alt(excludes)}) "' if excludes else ""
    ignore_flag = f"--ignore {','.join(excludes)} " if excludes else ""
    action_block = _upgrade_or_check_block(
        f"pacman -Su {ignore_flag}--noconfirm </dev/null",
        check_only,
        autoremove,
        autoremove_cmd,
    )
    return (
        'echo "__DISTRO__:arch"; '
        'echo "__STAGE__:UPDATE"; '
        "pacman -Sy --noconfirm </dev/null; "
        f"UPGRADABLE=$(LC_ALL=C pacman -Qu </dev/null{excl_pipe} || true); "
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


def _build_opensuse_body(
    check_only: bool,
    autoremove: bool,
    security_only: bool,
    excludes: list[str],
) -> str:
    excl_pipe = (
        f' | grep -Ev "\\|[[:space:]]*({_regex_alt(excludes)})[[:space:]]*\\|"'
        if excludes
        else ""
    )
    if security_only:
        list_cmd = f'UPGRADABLE=$(LC_ALL=C zypper --non-interactive list-patches --category security </dev/null | grep -i "security" | grep -i "needed"{excl_pipe} || true); '
        upgrade_cmd = "zypper --non-interactive patch --category security -y </dev/null"
    else:
        list_cmd = f'UPGRADABLE=$(LC_ALL=C zypper --non-interactive list-updates </dev/null | grep -E "^v[[:space:]]*\\|"{excl_pipe} || true); '
        if excludes:
            upgrade_cmd = (
                'PKGS=$(printf "%s\\n" "$UPGRADABLE" | while IFS="|" read -r _ _ p _; do printf "%s " $p; done); '
                "zypper --non-interactive update -y $PKGS </dev/null"
            )
        else:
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


def _build_alpine_body(
    check_only: bool,
    autoremove: bool,
    _security_only: bool,
    excludes: list[str],
) -> str:
    excl_pipe = f' | grep -Ev "^({_regex_alt(excludes)})-[0-9]"' if excludes else ""
    if excludes:
        upgrade_cmd = (
            'PKGS=$(printf "%s\\n" "$UPGRADABLE" | while read -r nv _; do t=${nv%-*}; printf "%s " "${t%-*}"; done); '
            "apk add --upgrade $PKGS </dev/null"
        )
    else:
        upgrade_cmd = "apk upgrade </dev/null"

    action_block = _upgrade_or_check_block(
        upgrade_cmd,
        check_only,
        autoremove,
        "apk cache clean </dev/null",
    )
    return (
        'echo "__DISTRO__:alpine"; '
        'echo "__STAGE__:UPDATE"; '
        "apk update </dev/null; "
        f'UPGRADABLE=$(LC_ALL=C apk version -l "<" </dev/null | grep " < "{excl_pipe} || true); '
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


def _build_auto_script(
    check_only: bool,
    autoremove: bool,
    security_only: bool,
    excludes: list[str],
) -> str:
    return (
        "set -e; "
        f"if command -v apt-get >/dev/null 2>&1; then {_build_debian_body(check_only, autoremove, security_only, excludes)}; "
        f"elif command -v dnf >/dev/null 2>&1; then {_build_dnf_yum_body('rhel_fedora', 'dnf', 'upgrade', check_only, autoremove, security_only, excludes)}; "
        f"elif command -v yum >/dev/null 2>&1; then {_build_dnf_yum_body('centos_yum', 'yum', 'update', check_only, autoremove, security_only, excludes)}; "
        f"elif command -v pacman >/dev/null 2>&1; then {_build_arch_body(check_only, autoremove, security_only, excludes)}; "
        f"elif command -v zypper >/dev/null 2>&1; then {_build_opensuse_body(check_only, autoremove, security_only, excludes)}; "
        f"elif command -v apk >/dev/null 2>&1; then {_build_alpine_body(check_only, autoremove, security_only, excludes)}; "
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
    "debian_ubuntu": lambda check_only, autoremove, sec, excl: (
        f"set -e; {_build_debian_body(check_only, autoremove, sec, excl)}"
    ),
    "rhel_fedora": lambda check_only, autoremove, sec, excl: (
        f"set -e; {_build_dnf_yum_body('rhel_fedora', 'dnf', 'upgrade', check_only, autoremove, sec, excl)}"
    ),
    "centos_yum": lambda check_only, autoremove, sec, excl: (
        f"set -e; {_build_dnf_yum_body('centos_yum', 'yum', 'update', check_only, autoremove, sec, excl)}"
    ),
    "arch": lambda check_only, autoremove, sec, excl: (
        f"set -e; {_build_arch_body(check_only, autoremove, sec, excl)}"
    ),
    "opensuse": lambda check_only, autoremove, sec, excl: (
        f"set -e; {_build_opensuse_body(check_only, autoremove, sec, excl)}"
    ),
    "alpine": lambda check_only, autoremove, sec, excl: (
        f"set -e; {_build_alpine_body(check_only, autoremove, sec, excl)}"
    ),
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
    exclude_packages: list[str] | None = None,
) -> str:
    """Return the single-line POSIX sh update or check-only script for the distro key."""
    spec = get_distro(distro_key)
    excludes = parse_exclude_packages(exclude_packages)
    return _SCRIPT_BUILDERS[spec.key](check_only, autoremove, security_only, excludes)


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


def build_health_snapshot_script() -> str:
    """Return a single-line POSIX sh script collecting OS, kernel, uptime, disk, RAM, and load."""
    return (
        'PRETTY_NAME=""; '
        "if [ -f /etc/os-release ]; then . /etc/os-release; fi; "
        'echo "__HEALTH_OS__:${PRETTY_NAME:-Linux}"; '
        'echo "__HEALTH_KERNEL__:$(uname -r 2>/dev/null || echo unknown)"; '
        'UP=$(uptime -p 2>/dev/null || uptime 2>/dev/null || echo unknown); '
        'echo "__HEALTH_UPTIME__:$UP"; '
        "set -- $(df -Pk / 2>/dev/null | tail -n 1); "
        "AVAIL_KB=${4:-0}; PCT_RAW=${5:-0}; PCT=${PCT_RAW%%%}; "
        'case "$AVAIL_KB" in *[!0-9]*|"") AVAIL_KB=0 ;; esac; '
        'case "$PCT" in *[!0-9]*|"") PCT=-1 ;; esac; '
        "MB=$((AVAIL_KB / 1024)); "
        'echo "__HEALTH_DISK_PCT__:$PCT"; '
        'echo "__HEALTH_DISK_FREE__:${MB}MB"; '
        "MT=0; MA=0; MF=0; MB_MEM=0; MC=0; "
        "if [ -r /proc/meminfo ]; then "
        "while read -r k v _; do "
        'case "$k" in '
        "MemTotal:) MT=$v ;; "
        "MemAvailable:) MA=$v ;; "
        "MemFree:) MF=$v ;; "
        "Buffers:) MB_MEM=$v ;; "
        "Cached:) MC=$v ;; "
        "esac; "
        "done < /proc/meminfo; "
        "fi; "
        'if [ "$MT" -gt 0 ]; then '
        'if [ "$MA" -gt 0 ]; then AV=$MA; else AV=$((MF + MB_MEM + MC)); fi; '
        "USED=$((MT - AV)); "
        'if [ "$USED" -lt 0 ]; then USED=0; fi; '
        "MPCT=$((USED * 100 / MT)); "
        "UM=$((USED / 1024)); TM=$((MT / 1024)); "
        'echo "__HEALTH_MEM_PCT__:$MPCT"; '
        'echo "__HEALTH_MEM_SUM__:${UM}/${TM}MB"; '
        "else "
        'echo "__HEALTH_MEM_PCT__:-1"; '
        'echo "__HEALTH_MEM_SUM__:N/A"; '
        "fi; "
        'L1=""; L2=""; L3=""; '
        "if [ -r /proc/loadavg ]; then read -r L1 L2 L3 _ < /proc/loadavg; fi; "
        'echo "__HEALTH_LOAD__:${L1:-?} ${L2:-?} ${L3:-?}"; '
        "if command -v openssl >/dev/null 2>&1 && [ -d /etc/letsencrypt/live ]; then "
        "for f in /etc/letsencrypt/live/*/cert.pem; do "
        'if [ -r "$f" ]; then '
        'd=$(basename "$(dirname "$f")"); '
        'ed=$(openssl x509 -enddate -noout -in "$f" 2>/dev/null | sed "s/^notAfter=//" || true); '
        'if [ -n "$ed" ]; then echo "__HEALTH_SSL__:$d|$ed"; fi; '
        "fi; "
        "done; "
        "fi"
    )


def list_distro_labels() -> list[str]:
    """Return ordered UI display labels for all supported distributions."""
    return [spec.label for spec in DISTROS]
