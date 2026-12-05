"""TLS/SSL certificate expiry checker (direct TLS handshake + Let's Encrypt probe parser)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
import socket
import ssl
from typing import Any, Callable

_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


@dataclass
class SslCertResult:
    """Certificate inspection result for a TLS endpoint or Let's Encrypt domain."""

    endpoint: str
    success: bool
    days_remaining: int | None = None
    expires_at: str = ""
    subject: str = ""
    issuer: str = ""
    error_message: str = ""


def parse_tls_endpoints(raw: str | list[str] | None) -> list[str]:
    """Validate and normalize comma-separated host or host:port TLS endpoints."""
    if raw is None:
        return []
    tokens = (
        [part.strip() for part in raw.split(",")]
        if isinstance(raw, str)
        else [str(part).strip() for part in raw]
    )
    result: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if not token:
            continue
        cleaned = token
        if "://" in cleaned:
            scheme, rest = cleaned.split("://", 1)
            if scheme.lower() not in ("https", "tls", "ssl"):
                raise ValueError(f"Unsupported scheme in TLS endpoint '{token}'.")
            cleaned = rest
        cleaned = cleaned.split("/", 1)[0].strip()
        if not cleaned or any(ch.isspace() for ch in cleaned):
            raise ValueError(f"Invalid TLS endpoint '{token}'.")

        host = cleaned
        port_part = ""
        if ":" in cleaned:
            host, port_part = cleaned.rsplit(":", 1)
            if not port_part.isdigit():
                raise ValueError(f"Invalid port in TLS endpoint '{token}'.")
            port_num = int(port_part)
            if not 1 <= port_num <= 65535:
                raise ValueError(f"TLS port must be between 1 and 65535 in '{token}'.")
            normalized = f"{host.lower()}:{port_num}" if port_num != 443 else host.lower()
        else:
            normalized = host.lower()

        if not _SAFE_HOST_RE.match(host):
            raise ValueError(f"Invalid hostname '{host}' in TLS endpoint.")
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def _split_host_port(endpoint: str) -> tuple[str, int]:
    if ":" in endpoint:
        host, port_str = endpoint.rsplit(":", 1)
        return host, int(port_str)
    return endpoint, 443


def _default_tls_connector(host: str, port: int, timeout: float) -> dict[str, Any]:
    ctx = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as tls_sock:
            return tls_sock.getpeercert() or {}


def _extract_rdn_cn(rdn_seq: Any) -> str:
    if not isinstance(rdn_seq, (list, tuple)):
        return ""
    for item in rdn_seq:
        if isinstance(item, (list, tuple)):
            for pair in item:
                if isinstance(pair, (list, tuple)) and len(pair) == 2 and pair[0] == "commonName":
                    return str(pair[1])
    return ""


def _days_from_not_after(not_after: str, now: datetime | None = None) -> tuple[int, str]:
    epoch_sec = ssl.cert_time_to_seconds(not_after.strip())
    expiry_dt = datetime.fromtimestamp(epoch_sec, tz=timezone.utc)
    ref_dt = now if now is not None else datetime.now(timezone.utc)
    if ref_dt.tzinfo is None:
        ref_dt = ref_dt.replace(tzinfo=timezone.utc)
    delta_days = int((expiry_dt - ref_dt).total_seconds() // 86400)
    return delta_days, expiry_dt.strftime("%Y-%m-%d")


def check_tls_endpoint(
    endpoint: str,
    timeout: float = 5.0,
    now: datetime | None = None,
    connector: Callable[[str, int, float], dict[str, Any]] | None = None,
) -> SslCertResult:
    """Connect over TLS to endpoint and compute days remaining before certificate expiry."""
    try:
        parsed_list = parse_tls_endpoints([endpoint])
        if not parsed_list:
            return SslCertResult(endpoint=endpoint, success=False, error_message="Empty TLS endpoint.")
        clean_ep = parsed_list[0]
        host, port = _split_host_port(clean_ep)
    except ValueError as exc:
        return SslCertResult(endpoint=endpoint, success=False, error_message=str(exc))

    conn_fn = connector or _default_tls_connector
    try:
        cert = conn_fn(host, port, timeout)
    except ssl.SSLCertVerificationError as exc:
        return SslCertResult(
            endpoint=clean_ep,
            success=False,
            error_message=f"Certificate verification failed: {exc.verify_message or exc}",
        )
    except Exception as exc:
        return SslCertResult(
            endpoint=clean_ep,
            success=False,
            error_message=f"TLS check failed ({type(exc).__name__}): {exc}",
        )

    not_after = str(cert.get("notAfter") or "").strip()
    if not not_after:
        return SslCertResult(
            endpoint=clean_ep,
            success=False,
            error_message="Certificate did not include a notAfter expiry field.",
        )

    try:
        days_remaining, expires_at = _days_from_not_after(not_after, now=now)
    except Exception as exc:
        return SslCertResult(
            endpoint=clean_ep,
            success=False,
            error_message=f"Could not parse certificate expiry '{not_after}': {exc}",
        )

    return SslCertResult(
        endpoint=clean_ep,
        success=True,
        days_remaining=days_remaining,
        expires_at=expires_at,
        subject=_extract_rdn_cn(cert.get("subject")),
        issuer=_extract_rdn_cn(cert.get("issuer")),
    )


def parse_letsencrypt_probe_entries(
    entries: list[str],
    now: datetime | None = None,
) -> list[SslCertResult]:
    """Parse `<domain>|<notAfter>` entries emitted by remote OpenSSL Let's Encrypt probes."""
    results: list[SslCertResult] = []
    for raw in entries:
        if "|" not in raw:
            continue
        domain, not_after = raw.split("|", 1)
        domain = domain.strip()
        not_after = not_after.strip()
        if not domain or not not_after:
            continue
        try:
            days_remaining, expires_at = _days_from_not_after(not_after, now=now)
            results.append(
                SslCertResult(
                    endpoint=domain,
                    success=True,
                    days_remaining=days_remaining,
                    expires_at=expires_at,
                )
            )
        except Exception as exc:
            results.append(
                SslCertResult(
                    endpoint=domain,
                    success=False,
                    error_message=f"Invalid cert date '{not_after}': {exc}",
                )
            )
    return results


def summarize_ssl_results(results: list[SslCertResult]) -> tuple[int | None, str]:
    """Summarize multiple SslCertResult records into (min_days, concise_label)."""
    if not results:
        return None, ""
    valid = [r for r in results if r.success and r.days_remaining is not None]
    if valid:
        soonest = min(valid, key=lambda r: r.days_remaining if r.days_remaining is not None else 999999)
        days = soonest.days_remaining if soonest.days_remaining is not None else 0
        if days < 0:
            return days, f"EXPIRED ({soonest.endpoint})"
        return days, f"{days}d ({soonest.endpoint})"
    first_err = results[0]
    return None, f"SSL err ({first_err.endpoint})"
