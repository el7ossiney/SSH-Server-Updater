"""Package version diff parser (`old -> new`) and best-effort rollback command helper."""

from __future__ import annotations

from dataclasses import dataclass
import re

_APT_UPGRADE_RE = re.compile(r"^Inst\s+(\S+)\s+\[([^\]]+)\]\s+\((\S+)")
_APT_NEW_RE = re.compile(r"^Inst\s+(\S+)\s+\((\S+)")
_NORMALIZED_RE = re.compile(r"^([^:\s]+):\s+(\S+)\s*->\s*(\S+)$")
_PACMAN_OR_DNF_DIFF_RE = re.compile(r"^(\S+)\s+(\S+)\s+->\s+(\S+)(?:\s+.*)?$")
_DNF_LEGACY_RE = re.compile(r"^([A-Za-z0-9.+_-]+)\.[A-Za-z0-9_]+\s+(\S+)\s+\S+$")
_APK_RE = re.compile(r"^(\S+)\s+<\s+(\S+)$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9.+:@_~-]+$")


@dataclass(frozen=True)
class PackageDiff:
    """Parsed package version transition."""

    name: str
    old_version: str
    new_version: str

    def format_line(self) -> str:
        """Render concise human-readable `name: old -> new` representation."""
        if self.old_version and self.new_version:
            return f"{self.name}: {self.old_version} -> {self.new_version}"
        if self.new_version:
            return f"{self.name} -> {self.new_version}"
        return self.name


def _strip_rpm_arch(pkg_token: str) -> str:
    if "." in pkg_token:
        base, arch = pkg_token.rsplit(".", 1)
        if arch in ("x86_64", "aarch64", "noarch", "i686", "armv7hl", "ppc64le", "s390x"):
            return base
    return pkg_token


def _split_apk_nv(nv: str) -> tuple[str, str]:
    parts = nv.rsplit("-", 2)
    if len(parts) == 3 and parts[0]:
        return parts[0], f"{parts[1]}-{parts[2]}"
    return nv, ""


def parse_package_line(raw_line: str, distro_key: str = "") -> PackageDiff | None:
    """Parse a raw package line from apt/dnf/yum/pacman/zypper/apk or normalized format."""
    line = (raw_line or "").strip()
    if not line:
        return None

    norm_m = _NORMALIZED_RE.match(line)
    if norm_m:
        return PackageDiff(name=norm_m.group(1), old_version=norm_m.group(2), new_version=norm_m.group(3))

    apt_m = _APT_UPGRADE_RE.match(line)
    if apt_m:
        return PackageDiff(name=apt_m.group(1), old_version=apt_m.group(2), new_version=apt_m.group(3))

    apt_new = _APT_NEW_RE.match(line)
    if apt_new:
        return PackageDiff(name=apt_new.group(1), old_version="", new_version=apt_new.group(2))

    if line.startswith("v") and "|" in line:
        cols = [c.strip() for c in line.split("|")]
        if len(cols) >= 5 and cols[2]:
            return PackageDiff(name=cols[2], old_version=cols[3], new_version=cols[4])

    apk_m = _APK_RE.match(line)
    if apk_m:
        pkg_name, old_ver = _split_apk_nv(apk_m.group(1))
        return PackageDiff(name=pkg_name, old_version=old_ver, new_version=apk_m.group(2))

    arrow_m = _PACMAN_OR_DNF_DIFF_RE.match(line)
    if arrow_m:
        raw_name, old_v, new_v = arrow_m.group(1), arrow_m.group(2), arrow_m.group(3)
        name = _strip_rpm_arch(raw_name) if distro_key in ("rhel_fedora", "centos_yum", "") else raw_name
        return PackageDiff(name=name, old_version=old_v, new_version=new_v)

    dnf_legacy = _DNF_LEGACY_RE.match(line)
    if dnf_legacy:
        return PackageDiff(name=dnf_legacy.group(1), old_version="", new_version=dnf_legacy.group(2))

    return None


def format_package_diffs(raw_lines: list[str], distro_key: str = "") -> list[str]:
    """Convert raw package output lines to `pkg: old -> new` strings when parseable."""
    formatted: list[str] = []
    for raw in raw_lines:
        parsed = parse_package_line(raw, distro_key=distro_key)
        formatted.append(parsed.format_line() if parsed is not None else raw)
    return formatted


def _infer_distro(distro_key: str, raw_lines: list[str]) -> str:
    clean = (distro_key or "").strip().lower()
    if clean and clean != "auto":
        return clean
    for raw in raw_lines:
        s = raw.strip()
        if s.startswith("Inst "):
            return "debian_ubuntu"
        if " < " in s:
            return "alpine"
        if s.startswith("v") and "|" in s:
            return "opensuse"
        if re.search(r"\.(x86_64|aarch64|noarch)\b", s):
            return "rhel_fedora"
    return ""


def _safe_pair(diff: PackageDiff) -> tuple[str, str] | None:
    if not diff.old_version:
        return None
    if not _SAFE_TOKEN_RE.match(diff.name) or not _SAFE_TOKEN_RE.match(diff.old_version):
        return None
    return diff.name, diff.old_version


def build_rollback_hint(distro_key: str, raw_lines: list[str]) -> str:
    """Return a best-effort rollback command hint for upgraded packages, or empty string."""
    if not raw_lines:
        return ""

    effective_distro = _infer_distro(distro_key, raw_lines)
    parsed_items = [parse_package_line(ln, distro_key=effective_distro) for ln in raw_lines]
    safe_pairs: list[tuple[str, str]] = []
    for item in parsed_items:
        if item is None:
            continue
        pair = _safe_pair(item)
        if pair is not None:
            safe_pairs.append(pair)

    if effective_distro in ("rhel_fedora", "centos_yum"):
        tool = "yum" if effective_distro == "centos_yum" else "dnf"
        lines = [
            f"# Recommended {tool.upper()} transaction rollback (best-effort):",
            f"sudo {tool} history undo last -y",
        ]
        if safe_pairs:
            specs = " ".join(f"{name}-{old}" for name, old in safe_pairs[:12])
            lines.append(f"# Or downgrade specific version(s): sudo {tool} downgrade -y {specs}")
        return "\n".join(lines)

    if not safe_pairs:
        return ""

    if effective_distro == "debian_ubuntu":
        specs = " ".join(f"{name}={old}" for name, old in safe_pairs[:15])
        return (
            "# Best-effort apt rollback (requires previous version in repo or /var/cache/apt/archives):\n"
            f"sudo apt-get install -y --allow-downgrades {specs}"
        )

    if effective_distro == "arch":
        pkgs = " ".join(f"/var/cache/pacman/pkg/{name}-{old}-*.pkg.tar.*" for name, old in safe_pairs[:10])
        return (
            "# Best-effort Arch rollback (requires cached packages in /var/cache/pacman/pkg):\n"
            f"sudo pacman -U {pkgs}"
        )

    if effective_distro == "opensuse":
        specs = " ".join(f"{name}={old}" for name, old in safe_pairs[:15])
        return (
            "# Best-effort openSUSE rollback:\n"
            f"sudo zypper install --oldpackage -y {specs}"
        )

    if effective_distro == "alpine":
        specs = " ".join(f"{name}={old}" for name, old in safe_pairs[:15])
        return (
            "# Best-effort Alpine rollback (requires old version in configured apk repositories):\n"
            f"sudo apk add {specs}"
        )

    specs = " ".join(f"{name}={old}" for name, old in safe_pairs[:15])
    return f"# Previous package versions (best-effort rollback reference):\n{specs}"
