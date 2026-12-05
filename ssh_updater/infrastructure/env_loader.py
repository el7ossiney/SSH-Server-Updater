"""Loader for SSH aliases and sudo passwords from a .env file."""

from pathlib import Path
import re

from ssh_updater.domain.distros import get_distro
from ssh_updater.domain.models import ServerTarget


def _unescape_double_quoted(raw: str) -> str:
    """Unescape \\\" and \\\\ inside double-quoted .env values."""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n and raw[i + 1] in ('"', "\\"):
            out.append(raw[i + 1])
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a .env file into a key/value dictionary."""
    env_path = Path(path)
    if not env_path.exists():
        return {}

    result: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue

        key_part, val_part = line.split("=", 1)
        key = key_part.strip()
        if not key:
            continue

        val = val_part.strip()
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = _unescape_double_quoted(val[1:-1])
        elif len(val) >= 2 and val[0] == "'" and val[-1] == "'":
            val = val[1:-1]

        result[key] = val

    return result


def normalize_alias_key(alias: str, prefix: str = "SUDO_PASSWORD_") -> str:
    """Convert an SSH alias to an uppercase env key with the given prefix."""
    cleaned = re.sub(r"[^A-Za-z0-9]", "_", alias.strip()).upper()
    return f"{prefix}{cleaned}"


def load_targets(env_path: Path) -> list[ServerTarget]:
    """Load deduplicated ServerTarget entries, sudo passwords, and distros from .env."""
    env = parse_env_file(env_path)
    raw_aliases = env.get("SSH_ALIASES", "")
    if not raw_aliases.strip():
        return []

    default_sudo = env.get("SUDO_PASSWORD", "")
    default_distro = env.get("DISTRO", "").strip() or "auto"
    targets: list[ServerTarget] = []
    seen: set[str] = set()

    for part in raw_aliases.split(","):
        alias = part.strip()
        if not alias or alias in seen:
            continue
        seen.add(alias)

        exact_pw_key = f"SUDO_PASSWORD_{alias}"
        norm_pw_key = normalize_alias_key(alias, "SUDO_PASSWORD_")
        if exact_pw_key in env:
            sudo_password = env[exact_pw_key]
        elif norm_pw_key in env:
            sudo_password = env[norm_pw_key]
        else:
            sudo_password = default_sudo

        exact_distro_key = f"DISTRO_{alias}"
        norm_distro_key = normalize_alias_key(alias, "DISTRO_")
        if exact_distro_key in env and env[exact_distro_key].strip():
            raw_distro = env[exact_distro_key].strip()
        elif norm_distro_key in env and env[norm_distro_key].strip():
            raw_distro = env[norm_distro_key].strip()
        else:
            raw_distro = default_distro

        distro = get_distro(raw_distro).key
        targets.append(ServerTarget(alias=alias, sudo_password=sudo_password, distro=distro))

    return targets
