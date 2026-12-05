"""Parser for OpenSSH client config (~/.ssh/config) to import server aliases."""

from dataclasses import dataclass
import glob
import os
from pathlib import Path
import shlex


@dataclass
class SshConfigHost:
    """Concrete host alias discovered in ~/.ssh/config."""

    alias: str
    hostname: str = ""
    user: str = ""
    port: str = ""
    proxy_jump: str = ""


def format_endpoint_summary(host: SshConfigHost) -> str:
    """Format `user@hostname:port via proxy_jump` summary when metadata is present."""
    endpoint = f"{host.user + '@' if host.user else ''}{host.hostname}" if host.hostname else ""
    if endpoint and host.port and host.port != "22":
        endpoint = f"{endpoint}:{host.port}"
    elif not endpoint and host.port and host.port != "22":
        endpoint = f"port {host.port}"
    if host.proxy_jump:
        return f"{endpoint} via {host.proxy_jump}".strip() if endpoint else f"via {host.proxy_jump}"
    return endpoint


def _strip_comment(line: str) -> str:
    """Strip # comments outside quotes."""
    in_quote: str | None = None
    for idx, ch in enumerate(line):
        if ch in ('"', "'"):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
        elif ch == "#" and in_quote is None:
            return line[:idx].strip()
    return line.strip()


def _split_directive(line: str) -> tuple[str, str]:
    """Split a config line into (directive_lower, rest_of_line)."""
    stripped = line.strip()
    if not stripped:
        return "", ""

    eq_pos = stripped.find("=")
    ws_pos = -1
    for idx, ch in enumerate(stripped):
        if ch.isspace():
            ws_pos = idx
            break

    if eq_pos != -1 and (ws_pos == -1 or eq_pos < ws_pos):
        key = stripped[:eq_pos].strip().lower()
        val = stripped[eq_pos + 1 :].strip()
        return key, val

    if ws_pos != -1:
        key = stripped[:ws_pos].strip().lower()
        val = stripped[ws_pos + 1 :].strip()
        return key, val

    return stripped.lower(), ""


def _tokenize_values(raw: str) -> list[str]:
    try:
        return shlex.split(raw)
    except ValueError:
        return raw.split()


def _is_concrete_alias(token: str) -> bool:
    return bool(token) and "*" not in token and "?" not in token and not token.startswith("!")


def _parse_file(
    file_path: Path,
    visited: set[Path],
    hosts_by_alias: dict[str, SshConfigHost],
) -> None:
    try:
        resolved = file_path.resolve()
    except OSError:
        resolved = file_path

    if resolved in visited or not file_path.is_file():
        return
    visited.add(resolved)

    try:
        lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return

    current_entries: list[SshConfigHost] = []

    for raw_line in lines:
        cleaned = _strip_comment(raw_line)
        if not cleaned:
            continue

        directive, value = _split_directive(cleaned)
        if not directive or not value:
            continue

        if directive == "include":
            for pattern in _tokenize_values(value):
                expanded = os.path.expanduser(pattern)
                pattern_path = Path(expanded)
                if not pattern_path.is_absolute():
                    pattern_path = file_path.parent / pattern_path
                for match in sorted(glob.glob(str(pattern_path), recursive=True)):
                    _parse_file(Path(match), visited, hosts_by_alias)
        elif directive == "host":
            current_entries = []
            for token in _tokenize_values(value):
                if not _is_concrete_alias(token):
                    continue
                if token not in hosts_by_alias:
                    hosts_by_alias[token] = SshConfigHost(alias=token)
                current_entries.append(hosts_by_alias[token])
        elif directive == "match":
            current_entries = []
        elif directive == "hostname" and current_entries:
            first_val = _tokenize_values(value)
            if first_val:
                for entry in current_entries:
                    if not entry.hostname:
                        entry.hostname = first_val[0]
        elif directive == "user" and current_entries:
            first_val = _tokenize_values(value)
            if first_val:
                for entry in current_entries:
                    if not entry.user:
                        entry.user = first_val[0]
        elif directive == "port" and current_entries:
            first_val = _tokenize_values(value)
            if first_val:
                for entry in current_entries:
                    if not entry.port:
                        entry.port = first_val[0]
        elif directive == "proxyjump" and current_entries:
            first_val = _tokenize_values(value)
            if first_val:
                for entry in current_entries:
                    if not entry.proxy_jump:
                        entry.proxy_jump = first_val[0]


def parse_ssh_config_hosts(config_path: Path | None = None) -> list[SshConfigHost]:
    """Parse concrete Host entries from an OpenSSH client config file."""
    target = Path(config_path) if config_path is not None else (Path.home() / ".ssh" / "config")
    if not target.exists():
        return []

    visited: set[Path] = set()
    hosts_by_alias: dict[str, SshConfigHost] = {}
    _parse_file(target, visited, hosts_by_alias)
    return list(hosts_by_alias.values())
