"""Check GitHub Releases for newer versions of SSH Server Updater."""

import json
import re
from typing import Any, Callable
import urllib.request


DEFAULT_REPO = "el7ossiney/SSH-Server-Updater"


def parse_version(tag: str) -> tuple[int, ...]:
    """Parse a semantic version string like 'v2.0.0' into a comparable integer tuple."""
    cleaned = (tag or "").strip().lstrip("vV")
    nums = re.findall(r"\d+", cleaned.split("-", 1)[0])
    if not nums:
        return (0,)
    return tuple(int(n) for n in nums[:4])


def check_latest_release(
    current_version: str,
    repo: str = DEFAULT_REPO,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[str, str] | None:
    """Return (latest_tag, html_url) if a newer GitHub release exists, else None."""
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "SSH-Server-Updater",
        },
    )
    try:
        with opener(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None

    if not isinstance(payload, dict):
        return None

    tag_name = str(payload.get("tag_name") or "").strip()
    html_url = str(payload.get("html_url") or "").strip()
    if not tag_name or not html_url.startswith("https://github.com/"):
        return None

    if parse_version(tag_name) > parse_version(current_version):
        return tag_name, html_url
    return None
