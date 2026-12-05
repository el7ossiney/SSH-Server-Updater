"""Safe JSON profile export and import (strictly excluding secrets/passwords)."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path

from ssh_updater.domain.distros import parse_exclude_packages
from ssh_updater.infrastructure.db_store import DatabaseStore
from ssh_updater.infrastructure.ssl_checker import parse_tls_endpoints


def export_profile(db: DatabaseStore, output_path: Path) -> int:
    """Export groups, server definitions, and non-secret notification settings to JSON."""
    servers = db.list_servers(only_enabled=False)
    payload = {
        "schema_version": 1,
        "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "groups": db.list_groups(),
        "servers": [
            {
                "alias": srv.alias,
                "distro": srv.distro,
                "group_name": srv.group_name,
                "autoremove": bool(srv.autoremove),
                "security_only": bool(srv.security_only),
                "health_check_cmd": srv.health_check_cmd,
                "pre_update_cmd": srv.pre_update_cmd,
                "exclude_packages": list(srv.exclude_packages),
                "tls_endpoints": list(srv.tls_endpoints),
                "enabled": bool(srv.enabled),
                "notes": srv.notes,
            }
            for srv in servers
        ],
        "notifications": {
            "desktop_enabled": db.get_setting("notify_desktop", "0") == "1",
            "only_on_alert": db.get_setting("notify_only_on_alert", "1") == "1",
        },
    }
    dest = Path(output_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return len(servers)


def import_profile(
    db: DatabaseStore,
    input_path: Path,
    overwrite_existing: bool = False,
) -> tuple[int, int]:
    """Import groups, server definitions, and safe notification prefs from a JSON profile."""
    src = Path(input_path)
    raw = json.loads(src.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("servers"), list):
        raise ValueError("Invalid profile file: expected JSON object with a 'servers' list.")

    existing_groups = {g.lower() for g in db.list_groups()}
    raw_groups = raw.get("groups") or []
    if isinstance(raw_groups, list):
        for g in raw_groups:
            clean_g = str(g or "").strip()
            if clean_g and clean_g.lower() != "all groups" and clean_g.lower() not in existing_groups:
                try:
                    db.add_group(clean_g)
                    existing_groups.add(clean_g.lower())
                except ValueError:
                    pass

    existing_by_alias = {s.alias.lower(): s for s in db.list_servers(only_enabled=False)}
    added = 0
    updated = 0

    for item in raw["servers"]:
        if not isinstance(item, dict):
            continue
        alias = str(item.get("alias") or "").strip()
        if not alias:
            continue
        distro = str(item.get("distro") or "auto").strip() or "auto"
        group_name = str(item.get("group_name") or "General").strip() or "General"
        autoremove = bool(item.get("autoremove", False))
        security_only = bool(item.get("security_only", False))
        health_check_cmd = str(item.get("health_check_cmd") or "").strip()
        pre_update_cmd = str(item.get("pre_update_cmd") or "").strip()
        raw_excludes = item.get("exclude_packages") or []
        exclude_packages = parse_exclude_packages(raw_excludes if isinstance(raw_excludes, (str, list)) else [])
        raw_tls = item.get("tls_endpoints") or []
        tls_endpoints = parse_tls_endpoints(raw_tls if isinstance(raw_tls, (str, list)) else [])
        enabled = bool(item.get("enabled", True))
        notes = str(item.get("notes") or "").strip()

        existing = existing_by_alias.get(alias.lower())
        if existing is None:
            db.add_server(
                alias=alias,
                sudo_password="",
                enabled=enabled,
                notes=notes,
                distro=distro,
                group_name=group_name,
                autoremove=autoremove,
                security_only=security_only,
                health_check_cmd=health_check_cmd,
                pre_update_cmd=pre_update_cmd,
                exclude_packages=exclude_packages,
                tls_endpoints=tls_endpoints,
            )
            added += 1
        elif overwrite_existing and existing.id is not None:
            db.update_server(
                server_id=existing.id,
                alias=alias,
                sudo_password=None,
                enabled=enabled,
                notes=notes,
                distro=distro,
                group_name=group_name,
                autoremove=autoremove,
                security_only=security_only,
                health_check_cmd=health_check_cmd,
                pre_update_cmd=pre_update_cmd,
                exclude_packages=exclude_packages,
                tls_endpoints=tls_endpoints,
            )
            updated += 1

    notif = raw.get("notifications")
    if isinstance(notif, dict):
        if "desktop_enabled" in notif:
            db.set_setting("notify_desktop", "1" if notif["desktop_enabled"] else "0")
        if "only_on_alert" in notif:
            db.set_setting("notify_only_on_alert", "1" if notif["only_on_alert"] else "0")

    return added, updated
