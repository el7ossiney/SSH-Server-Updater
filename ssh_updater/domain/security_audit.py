"""Read-only Linux security posture audit script, parser, and risk classifier."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ServerSecurityAudit:
    """Point-in-time read-only security posture audit for one Linux server."""

    alias: str
    success: bool
    firewall: str = ""
    open_ports: list[str] = field(default_factory=list)
    permit_root_login: str = ""
    password_auth: str = ""
    fail2ban: str = ""
    failed_logins: int = -1
    risk_level: str = "unknown"
    findings: list[str] = field(default_factory=list)
    error_message: str = ""
    checked_at: str = ""


def build_security_audit_script() -> str:
    """Return single-line POSIX sh read-only audit script (zero single quotes)."""
    return (
        'FW="unknown"; '
        "if command -v ufw >/dev/null 2>&1; then "
        'FW=$(ufw status 2>/dev/null | head -n 1 | sed "s/^Status:[[:space:]]*//" || echo "ufw:unknown"); '
        "elif command -v firewall-cmd >/dev/null 2>&1; then "
        'FW=$(firewall-cmd --state 2>/dev/null || echo "inactive"); '
        "elif command -v nft >/dev/null 2>&1; then "
        'if nft list ruleset 2>/dev/null | grep -q "table "; then FW="nftables:active"; else FW="nftables:empty"; fi; '
        "fi; "
        'echo "__AUDIT_FW__:$FW"; '
        'PORTS=""; '
        "if command -v ss >/dev/null 2>&1; then "
        'PORTS=$(ss -tuln 2>/dev/null | awk "NR>1 && /LISTEN/ {print \\$5}" | sed "s/.*://" | grep -E "^[0-9]+$" | sort -nu | head -n 25 | tr "\\n" "," | sed "s/,$//" || true); '
        "fi; "
        'echo "__AUDIT_PORTS__:$PORTS"; '
        'ROOT_SSH="unknown"; PASS_SSH="unknown"; '
        "if command -v sshd >/dev/null 2>&1; then "
        'ROOT_SSH=$(sshd -T 2>/dev/null | awk "/^permitrootlogin / {print \\$2; exit}" || true); '
        'PASS_SSH=$(sshd -T 2>/dev/null | awk "/^passwordauthentication / {print \\$2; exit}" || true); '
        "fi; "
        'if [ -z "$ROOT_SSH" ] || [ "$ROOT_SSH" = "unknown" ]; then '
        'if [ -r /etc/ssh/sshd_config ]; then '
        'ROOT_SSH=$(grep -iE "^[[:space:]]*PermitRootLogin[[:space:]]+" /etc/ssh/sshd_config | tail -n 1 | awk "{print \\$2}" || echo "unknown"); '
        "fi; fi; "
        'if [ -z "$PASS_SSH" ] || [ "$PASS_SSH" = "unknown" ]; then '
        'if [ -r /etc/ssh/sshd_config ]; then '
        'PASS_SSH=$(grep -iE "^[[:space:]]*PasswordAuthentication[[:space:]]+" /etc/ssh/sshd_config | tail -n 1 | awk "{print \\$2}" || echo "unknown"); '
        "fi; fi; "
        'echo "__AUDIT_SSHD_ROOT__:${ROOT_SSH:-unknown}"; '
        'echo "__AUDIT_SSHD_PASS__:${PASS_SSH:-unknown}"; '
        'F2B="not-installed"; '
        "if command -v fail2ban-client >/dev/null 2>&1; then "
        'if systemctl is-active fail2ban >/dev/null 2>&1; then F2B="active"; else F2B="inactive"; fi; '
        "elif command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files fail2ban.service >/dev/null 2>&1; then "
        'F2B=$(systemctl is-active fail2ban 2>/dev/null || echo "inactive"); '
        "fi; "
        'echo "__AUDIT_F2B__:$F2B"; '
        'FL="-1"; '
        "if [ -r /var/log/auth.log ]; then "
        'FL=$(grep -c "Failed password" /var/log/auth.log 2>/dev/null || echo "0"); '
        "elif [ -r /var/log/secure ]; then "
        'FL=$(grep -c "Failed password" /var/log/secure 2>/dev/null || echo "0"); '
        "elif command -v journalctl >/dev/null 2>&1; then "
        'FL=$(journalctl -u ssh -u sshd --since "24 hours ago" --no-pager 2>/dev/null | grep -c "Failed password" || echo "-1"); '
        "fi; "
        'echo "__AUDIT_FAILED_LOGINS__:$FL"'
    )


def _evaluate_risk(
    firewall: str,
    open_ports: list[str],
    permit_root: str,
    password_auth: str,
    fail2ban: str,
    failed_logins: int,
) -> tuple[str, list[str]]:
    findings: list[str] = []
    high_hit = False
    med_hit = False

    fw_low = firewall.strip().lower()
    fw_inactive = fw_low in ("inactive", "not running", "disabled", "nftables:empty")
    if permit_root.strip().lower() == "yes":
        findings.append("PermitRootLogin=yes")
        high_hit = True
    if fw_inactive and open_ports:
        findings.append(f"Firewall {firewall} with {len(open_ports)} open port(s)")
        high_hit = True
    elif fw_inactive:
        findings.append(f"Firewall {firewall}")
        med_hit = True

    if password_auth.strip().lower() == "yes":
        findings.append("PasswordAuthentication=yes")
        med_hit = True
    if fail2ban.strip().lower() in ("inactive", "not-installed", "failed"):
        findings.append(f"fail2ban={fail2ban}")
        med_hit = True
    if failed_logins >= 20:
        findings.append(f"{failed_logins} failed SSH logins")
        med_hit = True

    if high_hit:
        return "high", findings
    if med_hit:
        return "medium", findings
    return "low", findings


def parse_security_audit_output(
    alias: str,
    stdout: str,
    exit_code: int,
    checked_at: str,
    error_message: str = "",
) -> ServerSecurityAudit:
    """Parse __AUDIT_*__ markers into ServerSecurityAudit with computed risk level."""
    if exit_code != 0:
        return ServerSecurityAudit(
            alias=alias,
            success=False,
            risk_level="offline",
            error_message=error_message or f"Audit failed with exit code {exit_code}.",
            checked_at=checked_at,
        )

    data: dict[str, str] = {}
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if line.startswith("__AUDIT_") and ":" in line:
            key, val = line.split(":", 1)
            data[key] = val.strip()

    firewall = data.get("__AUDIT_FW__", "unknown") or "unknown"
    raw_ports = data.get("__AUDIT_PORTS__", "")
    open_ports = [p.strip() for p in raw_ports.split(",") if p.strip()]
    permit_root = data.get("__AUDIT_SSHD_ROOT__", "unknown") or "unknown"
    password_auth = data.get("__AUDIT_SSHD_PASS__", "unknown") or "unknown"
    fail2ban = data.get("__AUDIT_F2B__", "unknown") or "unknown"
    try:
        failed_logins = int(data.get("__AUDIT_FAILED_LOGINS__", "-1"))
    except ValueError:
        failed_logins = -1

    risk_level, findings = _evaluate_risk(
        firewall=firewall,
        open_ports=open_ports,
        permit_root=permit_root,
        password_auth=password_auth,
        fail2ban=fail2ban,
        failed_logins=failed_logins,
    )

    return ServerSecurityAudit(
        alias=alias,
        success=True,
        firewall=firewall,
        open_ports=open_ports,
        permit_root_login=permit_root,
        password_auth=password_auth,
        fail2ban=fail2ban,
        failed_logins=failed_logins,
        risk_level=risk_level,
        findings=findings,
        checked_at=checked_at,
    )
