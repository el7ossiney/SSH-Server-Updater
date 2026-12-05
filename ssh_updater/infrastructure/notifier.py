"""Desktop notifications and HTTPS webhook alerts (Discord, Slack, Telegram)."""

from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
import json
import os
import smtplib
import ssl
import subprocess
import sys
from typing import Any, Callable
from urllib.parse import urlparse
import urllib.request

from ssh_updater import APP_VERSION
from ssh_updater.domain.health import (
    HealthThresholds,
    filter_deduplicated_health_alerts,
    is_health_alert,
    snapshot_alert_reasons,
)
from ssh_updater.domain.models import ServerHealthSnapshot, ServerRunResult
from ssh_updater.infrastructure.ssh_parsers import scrub_secret


WEBHOOK_TYPES = ("none", "discord", "slack", "telegram", "custom_webhook", "smtp")


@dataclass
class NotificationConfig:
    """Notification, webhook, and SMTP email configuration persisted in app_settings."""

    desktop_enabled: bool = False
    webhook_type: str = "none"
    webhook_url: str = ""
    telegram_chat_id: str = ""
    only_on_alert: bool = True
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_to: str = ""
    smtp_use_tls: bool = True


def _safe_int(raw: str, default: int) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def load_notification_config(db: Any) -> NotificationConfig:
    """Load NotificationConfig from DatabaseStore."""
    wtype = db.get_setting("notify_webhook_type", "none").strip().lower()
    if wtype not in WEBHOOK_TYPES:
        wtype = "none"
    return NotificationConfig(
        desktop_enabled=db.get_setting("notify_desktop", "0") == "1",
        webhook_type=wtype,
        webhook_url=db.get_secret_setting("notify_webhook_url"),
        telegram_chat_id=db.get_setting("notify_telegram_chat_id", ""),
        only_on_alert=db.get_setting("notify_only_on_alert", "1") == "1",
        smtp_host=db.get_setting("notify_smtp_host", ""),
        smtp_port=_safe_int(db.get_setting("notify_smtp_port", "587"), 587),
        smtp_user=db.get_setting("notify_smtp_user", ""),
        smtp_password=db.get_secret_setting("notify_smtp_password"),
        smtp_from=db.get_setting("notify_smtp_from", ""),
        smtp_to=db.get_setting("notify_smtp_to", ""),
        smtp_use_tls=db.get_setting("notify_smtp_tls", "1") == "1",
    )


def save_notification_config(db: Any, config: NotificationConfig) -> None:
    """Persist NotificationConfig into DatabaseStore with encrypted secrets."""
    wtype = config.webhook_type.strip().lower()
    if wtype not in WEBHOOK_TYPES:
        wtype = "none"
    db.set_setting("notify_desktop", "1" if config.desktop_enabled else "0")
    db.set_setting("notify_webhook_type", wtype)
    db.set_secret_setting("notify_webhook_url", config.webhook_url.strip())
    db.set_setting("notify_telegram_chat_id", config.telegram_chat_id.strip())
    db.set_setting("notify_only_on_alert", "1" if config.only_on_alert else "0")
    db.set_setting("notify_smtp_host", config.smtp_host.strip())
    db.set_setting("notify_smtp_port", str(max(1, min(int(config.smtp_port or 587), 65535))))
    db.set_setting("notify_smtp_user", config.smtp_user.strip())
    db.set_secret_setting("notify_smtp_password", config.smtp_password)
    db.set_setting("notify_smtp_from", config.smtp_from.strip())
    db.set_setting("notify_smtp_to", config.smtp_to.strip())
    db.set_setting("notify_smtp_tls", "1" if config.smtp_use_tls else "0")


def validate_https_url(url: str) -> str:
    """Validate that a webhook URL uses HTTPS and includes a host."""
    raw = url or ""
    if any(ch in ("\r", "\n", "\0") for ch in raw):
        raise ValueError("Webhook URL must be a valid https:// URL.")
    clean = raw.strip()
    if not clean or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        raise ValueError("Webhook URL must be a valid https:// URL.")
    parsed = urlparse(clean)
    if parsed.scheme.lower() != "https" or not parsed.netloc or not parsed.hostname:
        raise ValueError("Webhook URL must be a valid https:// URL.")
    return clean


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect handler allowing only valid https:// webhook targets."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        validate_https_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def send_desktop_notification(title: str, message: str) -> bool:
    """Display an OS-native desktop notification without blocking."""
    try:
        if sys.platform == "win32":
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "Add-Type -AssemblyName System.Drawing; "
                "$n = New-Object System.Windows.Forms.NotifyIcon; "
                "$n.Icon = [System.Drawing.SystemIcons]::Information; "
                "$n.Visible = $true; "
                "$n.ShowBalloonTip(5000, $env:SSH_UPD_TITLE, $env:SSH_UPD_MSG, "
                "[System.Windows.Forms.ToolTipIcon]::Info); "
                "Start-Sleep -Seconds 6; $n.Dispose()"
            )
            env = dict(os.environ)
            env["SSH_UPD_TITLE"] = title[:120]
            env["SSH_UPD_MSG"] = message[:500]
            kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "env": env,
            }
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            subprocess.Popen(["powershell", "-NoProfile", "-Command", ps_script], **kwargs)
            return True

        if sys.platform == "darwin":
            subprocess.Popen(
                [
                    "osascript",
                    "-e",
                    "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run",
                    title[:120],
                    message[:500],
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True

        subprocess.Popen(
            ["notify-send", title[:120], message[:500]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception:
        return False


def _resolve_telegram_endpoint(raw_url_or_token: str) -> str:
    clean = (raw_url_or_token or "").strip()
    if not clean:
        raise ValueError("Telegram bot token or sendMessage URL is required.")
    if "://" in clean:
        return validate_https_url(clean)
    if any(ch.isspace() or ch in "/?#" for ch in clean):
        raise ValueError("Invalid Telegram bot token format.")
    return validate_https_url(f"https://api.telegram.org/bot{clean}/sendMessage")


def send_smtp_email(
    config: NotificationConfig,
    title: str,
    body: str,
    smtp_factory: Callable[..., Any] = smtplib.SMTP,
    smtp_ssl_factory: Callable[..., Any] = smtplib.SMTP_SSL,
) -> tuple[bool, str]:
    """Send an email notification using stdlib smtplib (STARTTLS or SSL)."""
    host = config.smtp_host.strip()
    if not host or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in host):
        return False, "SMTP host is required."
    try:
        port = int(config.smtp_port)
    except (TypeError, ValueError):
        return False, "SMTP port must be a valid integer (1-65535)."
    if not 1 <= port <= 65535:
        return False, "SMTP port must be between 1 and 65535."

    recipients = [addr.strip() for addr in config.smtp_to.split(",") if addr.strip()]
    if not recipients or any(
        "@" not in addr or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in addr)
        for addr in recipients
    ):
        return False, "Valid SMTP recipient email(s) are required."
    sender = (config.smtp_from or config.smtp_user).strip()
    if (
        not sender
        or "@" not in sender
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in sender)
    ):
        return False, "Valid SMTP sender email is required."

    msg = EmailMessage()
    msg["Subject"] = title.replace("\r", " ").replace("\n", " ").strip()
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)

    try:
        tls_context = ssl.create_default_context()
        if port == 465:
            client_ctx = (
                smtp_ssl_factory(host, port, timeout=10, context=tls_context)
                if smtp_ssl_factory is smtplib.SMTP_SSL
                else smtp_ssl_factory(host, port, timeout=10)
            )
        else:
            client_ctx = smtp_factory(host, port, timeout=10)
        with client_ctx as client:
            if port != 465 and config.smtp_use_tls and hasattr(client, "starttls"):
                if smtp_factory is smtplib.SMTP:
                    client.starttls(context=tls_context)
                else:
                    client.starttls()
            if config.smtp_user.strip():
                client.login(config.smtp_user.strip(), config.smtp_password)
            client.send_message(msg)
        return True, f"SMTP email sent to {len(recipients)} recipient(s)."
    except Exception as exc:
        safe_err = scrub_secret(str(exc), config.smtp_password)
        return False, f"SMTP delivery failed ({type(exc).__name__}): {safe_err}"


def send_webhook(
    config: NotificationConfig,
    title: str,
    body: str,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[bool, str]:
    """Send a Discord, Slack, Telegram, Custom JSON Webhook, or SMTP Email alert."""
    wtype = (config.webhook_type or "none").strip().lower()
    if wtype == "none":
        return True, "No webhook configured."
    if wtype == "smtp":
        return send_smtp_email(config, title, body)

    try:
        if wtype == "discord":
            target_url = validate_https_url(config.webhook_url)
            payload = {"content": f"**{title}**\n{body}"}
        elif wtype == "slack":
            target_url = validate_https_url(config.webhook_url)
            payload = {"text": f"*{title}*\n{body}"}
        elif wtype == "telegram":
            chat_id = config.telegram_chat_id.strip()
            if not chat_id:
                return False, "Telegram Chat ID is required."
            target_url = _resolve_telegram_endpoint(config.webhook_url)
            payload = {"chat_id": chat_id, "text": f"{title}\n{body}"}
        elif wtype == "custom_webhook":
            target_url = validate_https_url(config.webhook_url)
            payload = {
                "title": title,
                "message": body,
                "text": f"{title}\n{body}",
                "source": "SSH-Server-Updater",
                "version": APP_VERSION,
            }
        else:
            return False, f"Unsupported webhook type: {wtype}"

        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            target_url,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "User-Agent": f"SSH-Server-Updater/{APP_VERSION}",
            },
        )
        effective_opener = (
            urllib.request.build_opener(_HttpsOnlyRedirectHandler()).open
            if opener is urllib.request.urlopen
            else opener
        )
        with effective_opener(req, timeout=10) as resp:
            status_code = getattr(resp, "status", 200)
            if 200 <= int(status_code) < 300:
                return True, f"Webhook sent ({wtype})."
            return False, f"Webhook returned HTTP {status_code}."
    except ValueError as exc:
        return False, str(exc)
    except Exception as exc:
        return False, f"Webhook delivery failed ({type(exc).__name__})."


def notify_batch_summary(
    config: NotificationConfig,
    results: list[ServerRunResult],
    check_only: bool = False,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[bool, str]:
    """Send desktop and/or webhook notification summarizing a batch run."""
    if not results:
        return True, "No results to notify."

    failed_list = [r for r in results if not r.success and not r.cancelled]
    reboot_list = [r for r in results if r.success and r.reboot_required]
    upgraded_list = [r for r in results if r.success and r.upgraded]
    updates_avail_list = [r for r in results if r.success and r.updates_found > 0]

    if config.only_on_alert and not failed_list and not reboot_list:
        return True, "Skipped notification (no failures or reboots required)."

    mode = "Check Only" if check_only else "Update Run"
    title = f"SSH Server Updater — {mode} Summary"
    lines = [
        f"Checked: {len(results)} | Upgraded: {len(upgraded_list)} | "
        f"With Updates: {len(updates_avail_list)} | Needs Reboot: {len(reboot_list)} | Failed: {len(failed_list)}"
    ]
    if reboot_list:
        lines.append("Reboot required: " + ", ".join(r.alias for r in reboot_list))
    if failed_list:
        lines.append(
            "Failed: " + ", ".join(f"{r.alias} ({r.error_message})" for r in failed_list)
        )
    body = "\n".join(lines)

    desktop_sent = False
    if config.desktop_enabled:
        desktop_sent = send_desktop_notification(title, body)

    if config.webhook_type != "none":
        ok, msg = send_webhook(config, title, body, opener=opener)
        return ok, msg

    if desktop_sent:
        return True, "Desktop notification sent."
    return True, "Notifications disabled."


def notify_health_summary(
    config: NotificationConfig,
    snapshots: list[ServerHealthSnapshot],
    opener: Callable[..., Any] = urllib.request.urlopen,
    thresholds: HealthThresholds | None = None,
    db: Any = None,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Send desktop and/or webhook alert summarizing a scheduled health sweep with optional dedup."""
    if not snapshots:
        return True, "No health snapshots to notify."

    recovered_list: list[ServerHealthSnapshot] = []
    if db is not None:
        prev_states = db.get_health_alert_states()
        to_alert, recovered_list, updated_states = filter_deduplicated_health_alerts(
            snapshots,
            prev_states=prev_states,
            thresholds=thresholds,
            now=now,
        )
        for alias, (sev, notified_at) in updated_states.items():
            db.upsert_health_alert_state(alias, sev, notified_at)
        alert_items = [(s, snapshot_alert_reasons(s, thresholds=thresholds)) for s in to_alert]
    else:
        alert_items = [
            (snap, snapshot_alert_reasons(snap, thresholds=thresholds))
            for snap in snapshots
            if is_health_alert(snap, thresholds=thresholds)
        ]

    if config.only_on_alert and not alert_items and not recovered_list:
        if db is not None and any(is_health_alert(s, thresholds=thresholds) for s in snapshots):
            return True, "Skipped notification (duplicate alert within cooldown)."
        return True, "Skipped notification (all servers healthy)."

    online = sum(1 for s in snapshots if s.success)
    offline = len(snapshots) - online
    if alert_items:
        title = "SSH Server Updater — Health Alert"
    elif recovered_list:
        title = "SSH Server Updater — Health Recovered"
    else:
        title = "SSH Server Updater — Health Check Summary"

    lines = [
        f"Scanned: {len(snapshots)} | Online: {online} | Offline: {offline} | Alerts: {len(alert_items)}"
    ]
    for snap, reasons in alert_items[:15]:
        lines.append(f"- {snap.alias}: {', '.join(reasons)}")
    if len(alert_items) > 15:
        lines.append(f"...and {len(alert_items) - 15} more server(s).")
    if recovered_list:
        lines.append("Recovered: " + ", ".join(s.alias for s in recovered_list))
    body = "\n".join(lines)

    desktop_sent = False
    if config.desktop_enabled:
        desktop_sent = send_desktop_notification(title, body)

    if config.webhook_type != "none":
        return send_webhook(config, title, body, opener=opener)

    if desktop_sent:
        return True, "Desktop notification sent."
    return True, "Notifications disabled."
