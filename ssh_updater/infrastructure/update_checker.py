"""Check GitHub Releases, verify SHA-256 checksums, and launch verified updates."""

from dataclasses import dataclass
import hashlib
import hmac
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable
from urllib.parse import urlparse
import urllib.error
import urllib.request


DEFAULT_REPO = "el7ossiney/SSH-Server-Updater"
_ALLOWED_ASSET_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")


@dataclass(frozen=True)
class ReleaseInfo:
    """Verified metadata for a newer GitHub Release and its platform binary."""

    tag: str
    html_url: str
    asset_name: str = ""
    asset_url: str = ""
    checksums_url: str = ""


def parse_version(tag: str) -> tuple[int, ...]:
    """Parse a semantic version string like 'v2.2.0' into a comparable integer tuple."""
    cleaned = (tag or "").strip().lstrip("vV")
    nums = re.findall(r"\d+", cleaned.split("-", 1)[0])
    if not nums:
        return (0,)
    return tuple(int(n) for n in nums[:4])


def _expected_asset_name(platform: str | None = None) -> str:
    target = platform or sys.platform
    if target == "win32":
        return "SSH-Server-Updater-Setup.exe"
    if target == "darwin":
        return "SSH-Server-Updater-macos"
    return "SSH-Server-Updater-linux"


def _validate_github_asset_url(url: str) -> str:
    clean = (url or "").strip()
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or host not in _ALLOWED_ASSET_HOSTS:
        raise ValueError(f"Untrusted release download URL: '{clean}'.")
    return clean


def _safe_asset_url(url: str) -> str:
    try:
        return _validate_github_asset_url(url)
    except ValueError:
        return ""


def check_latest_release_info(
    current_version: str,
    repo: str = DEFAULT_REPO,
    platform: str | None = None,
    opener: Callable[..., Any] = urllib.request.urlopen,
    etag_cache: dict[str, str] | None = None,
) -> ReleaseInfo | None:
    """Return ReleaseInfo if a newer GitHub release exists, else None."""
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "SSH-Server-Updater",
    }
    if etag_cache and etag_cache.get("etag"):
        headers["If-None-Match"] = etag_cache["etag"]

    req = urllib.request.Request(api_url, headers=headers)
    try:
        with opener(req, timeout=5) as resp:
            if etag_cache is not None:
                resp_headers = getattr(resp, "headers", None)
                if resp_headers is not None and hasattr(resp_headers, "get"):
                    etag_val = resp_headers.get("ETag") or resp_headers.get("etag")
                    if etag_val:
                        etag_cache["etag"] = str(etag_val).strip()
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:
            pass
        return None
    except Exception:
        return None

    if not isinstance(payload, dict):
        return None

    tag_name = str(payload.get("tag_name") or "").strip()
    html_url = str(payload.get("html_url") or "").strip()
    if not tag_name or not html_url.startswith("https://github.com/"):
        return None

    if parse_version(tag_name) <= parse_version(current_version):
        return None

    expected_name = _expected_asset_name(platform)
    asset_url = ""
    checksums_url = ""
    assets = payload.get("assets")
    if isinstance(assets, list):
        for item in assets:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            dl_url = _safe_asset_url(str(item.get("browser_download_url") or ""))
            if not dl_url:
                continue
            if name == expected_name:
                asset_url = dl_url
            elif name == "SHA256SUMS.txt":
                checksums_url = dl_url

    return ReleaseInfo(
        tag=tag_name,
        html_url=html_url,
        asset_name=expected_name if asset_url else "",
        asset_url=asset_url,
        checksums_url=checksums_url,
    )


def check_latest_release(
    current_version: str,
    repo: str = DEFAULT_REPO,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[str, str] | None:
    """Return (latest_tag, html_url) if a newer GitHub release exists, else None."""
    info = check_latest_release_info(current_version, repo=repo, opener=opener)
    if info is None:
        return None
    return info.tag, info.html_url


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse sha256sum output lines into {filename: lowercase_hex_digest}."""
    parsed: dict[str, str] = {}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _SHA256_LINE_RE.match(line)
        if not match:
            continue
        digest = match.group(1).lower()
        name = Path(match.group(2).strip()).name
        if name:
            parsed[name] = digest
    return parsed


def download_and_verify_release(
    release: ReleaseInfo,
    dest_dir: Path,
    opener: Callable[..., Any] = urllib.request.urlopen,
    on_progress: Callable[[int, int], None] | None = None,
    max_bytes: int = 200 * 1024 * 1024,
) -> Path:
    """Download SHA256SUMS.txt and release asset over HTTPS, verify SHA-256 fail-closed."""
    asset_name = Path(release.asset_name or _expected_asset_name()).name
    if not asset_name:
        raise ValueError("Missing release asset name.")
    asset_url = _validate_github_asset_url(release.asset_url)
    checksums_url = _validate_github_asset_url(release.checksums_url)

    sums_req = urllib.request.Request(
        checksums_url,
        headers={"User-Agent": "SSH-Server-Updater"},
    )
    with opener(sums_req, timeout=15) as sums_resp:
        sums_text = sums_resp.read(1024 * 1024).decode("utf-8", errors="replace")

    checksums = parse_sha256sums(sums_text)
    expected_digest = checksums.get(asset_name)
    if not expected_digest:
        raise ValueError(f"Checksum entry for '{asset_name}' was not found in SHA256SUMS.txt.")

    out_dir = Path(dest_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    part_path = out_dir / f"{asset_name}.part"
    final_path = out_dir / asset_name

    asset_req = urllib.request.Request(
        asset_url,
        headers={"User-Agent": "SSH-Server-Updater"},
    )
    hasher = hashlib.sha256()
    downloaded = 0

    try:
        with opener(asset_req, timeout=60) as resp:
            raw_len = ""
            if hasattr(resp, "headers") and resp.headers is not None:
                raw_len = str(resp.headers.get("Content-Length") or "").strip()
            total_bytes = int(raw_len) if raw_len.isdigit() else 0

            with part_path.open("wb") as fh:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        raise ValueError("Downloaded file exceeds maximum allowed size.")
                    fh.write(chunk)
                    hasher.update(chunk)
                    if on_progress is not None:
                        on_progress(downloaded, total_bytes)

        actual_digest = hasher.hexdigest().lower()
        if not hmac.compare_digest(actual_digest, expected_digest):
            raise ValueError(
                f"SHA-256 verification failed for '{asset_name}' "
                f"(expected {expected_digest[:12]}..., got {actual_digest[:12]}...)."
            )

        part_path.replace(final_path)
        if sys.platform != "win32":
            final_path.chmod(0o755)
        return final_path
    except Exception:
        try:
            if part_path.exists():
                part_path.unlink()
        except OSError:
            pass
        raise


def launch_windows_installer(
    installer_path: Path,
    popen_factory: Callable[..., Any] = subprocess.Popen,
) -> None:
    """Start the verified Windows installer executable directly without a shell."""
    path = Path(installer_path)
    if not path.is_file():
        raise FileNotFoundError(f"Verified installer not found: {path}")
    popen_factory([str(path)])
