"""SQLite store for SSH server targets (DPAPI-encrypted secrets) and run logs."""

from contextlib import closing
import csv
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3

from ssh_updater.domain.distros import get_distro, parse_exclude_packages
from ssh_updater.domain.models import CommandSnippet, RunLogEntry, ServerTarget
from ssh_updater.infrastructure.env_loader import load_targets
from ssh_updater.infrastructure.report_html import export_logs_html as render_logs_html
from ssh_updater.infrastructure.secret_box import protect_secret, unprotect_secret


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS servers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alias TEXT NOT NULL UNIQUE,
    sudo_password_enc BLOB NOT NULL DEFAULT X'',
    distro TEXT NOT NULL DEFAULT 'auto',
    group_name TEXT NOT NULL DEFAULT 'General',
    autoremove INTEGER NOT NULL DEFAULT 0,
    security_only INTEGER NOT NULL DEFAULT 0,
    health_check_cmd TEXT NOT NULL DEFAULT '',
    pre_update_cmd TEXT NOT NULL DEFAULT '',
    exclude_packages TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_run_at TEXT NOT NULL DEFAULT '',
    last_status TEXT NOT NULL DEFAULT '',
    last_updates INTEGER NOT NULL DEFAULT 0,
    last_reboot_required INTEGER NOT NULL DEFAULT 0,
    last_reboot_packages TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS run_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    alias TEXT NOT NULL,
    action TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    duration_sec REAL NOT NULL,
    status TEXT NOT NULL,
    success INTEGER NOT NULL,
    updates_found INTEGER NOT NULL DEFAULT 0,
    upgraded INTEGER NOT NULL DEFAULT 0,
    reboot_required INTEGER NOT NULL DEFAULT 0,
    reboot_packages TEXT NOT NULL DEFAULT '',
    packages TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    output_log TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    secret_enc BLOB NOT NULL DEFAULT X''
);

CREATE TABLE IF NOT EXISTS command_snippets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    command TEXT NOT NULL,
    use_sudo INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_run_logs_alias_id ON run_logs (alias, id DESC);
CREATE INDEX IF NOT EXISTS idx_run_logs_started_at ON run_logs (started_at DESC);
"""


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _encode_packages(packages: list[str]) -> str:
    if not packages:
        return ""
    return json.dumps(list(packages), ensure_ascii=False)


def _decode_packages(raw: str) -> list[str]:
    if not raw or not raw.strip():
        return []
    stripped = raw.strip()
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list):
                return [str(item) for item in parsed if str(item).strip()]
        except json.JSONDecodeError:
            pass
    return [part.strip() for part in stripped.split(",") if part.strip()]


class DatabaseStore:
    """Thread-safe SQLite store for servers and execution history logs."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            with conn:
                conn.executescript(SCHEMA_SQL)
                cols = {
                    str(row["name"])
                    for row in conn.execute("PRAGMA table_info(servers)").fetchall()
                }
                if "distro" not in cols:
                    conn.execute(
                        "ALTER TABLE servers ADD COLUMN distro TEXT NOT NULL DEFAULT 'auto'"
                    )
                if "group_name" not in cols:
                    conn.execute(
                        "ALTER TABLE servers ADD COLUMN group_name TEXT NOT NULL DEFAULT 'General'"
                    )
                if "autoremove" not in cols:
                    conn.execute(
                        "ALTER TABLE servers ADD COLUMN autoremove INTEGER NOT NULL DEFAULT 0"
                    )
                if "security_only" not in cols:
                    conn.execute(
                        "ALTER TABLE servers ADD COLUMN security_only INTEGER NOT NULL DEFAULT 0"
                    )
                if "health_check_cmd" not in cols:
                    conn.execute(
                        "ALTER TABLE servers ADD COLUMN health_check_cmd TEXT NOT NULL DEFAULT ''"
                    )
                if "pre_update_cmd" not in cols:
                    conn.execute(
                        "ALTER TABLE servers ADD COLUMN pre_update_cmd TEXT NOT NULL DEFAULT ''"
                    )
                if "exclude_packages" not in cols:
                    conn.execute(
                        "ALTER TABLE servers ADD COLUMN exclude_packages TEXT NOT NULL DEFAULT ''"
                    )
                log_cols = {
                    str(row["name"])
                    for row in conn.execute("PRAGMA table_info(run_logs)").fetchall()
                }
                if "packages" not in log_cols:
                    conn.execute(
                        "ALTER TABLE run_logs ADD COLUMN packages TEXT NOT NULL DEFAULT ''"
                    )
                now = _now_str()
                conn.execute(
                    "INSERT OR IGNORE INTO groups (name, created_at) VALUES (?, ?)",
                    ("General", now),
                )
                existing_groups = conn.execute(
                    "SELECT DISTINCT group_name FROM servers WHERE TRIM(group_name) <> ''"
                ).fetchall()
                for row in existing_groups:
                    conn.execute(
                        "INSERT OR IGNORE INTO groups (name, created_at) VALUES (?, ?)",
                        (str(row["group_name"]).strip(), now),
                    )
                snip_count = conn.execute("SELECT COUNT(*) AS cnt FROM command_snippets").fetchone()
                if snip_count and int(snip_count["cnt"]) == 0:
                    defaults = (
                        ("Uptime & Load", "uptime", 0),
                        ("Disk Usage", "df -h / /boot 2>/dev/null || df -h /", 0),
                        ("Memory Usage", "free -h", 0),
                        ("Failed Systemd Units", "systemctl --failed --no-pager", 0),
                    )
                    for name, cmd, use_sudo in defaults:
                        conn.execute(
                            "INSERT OR IGNORE INTO command_snippets (name, command, use_sudo, created_at) VALUES (?, ?, ?, ?)",
                            (name, cmd, use_sudo, now),
                        )

    @staticmethod
    def _row_to_server(row: sqlite3.Row) -> ServerTarget:
        enc_blob = bytes(row["sudo_password_enc"] or b"")
        raw_distro = str(row["distro"] or "auto")
        try:
            distro_key = get_distro(raw_distro).key
        except ValueError:
            distro_key = "auto"

        group_name = str(row["group_name"] or "").strip() or "General"
        return ServerTarget(
            id=int(row["id"]),
            alias=str(row["alias"]),
            sudo_password=unprotect_secret(enc_blob),
            distro=distro_key,
            group_name=group_name,
            autoremove=bool(row["autoremove"]),
            security_only=bool(row["security_only"]),
            health_check_cmd=str(row["health_check_cmd"] or ""),
            pre_update_cmd=str(row["pre_update_cmd"] or ""),
            exclude_packages=_decode_packages(str(row["exclude_packages"] or "")),
            enabled=bool(row["enabled"]),
            notes=str(row["notes"] or ""),
            last_run_at=str(row["last_run_at"] or ""),
            last_status=str(row["last_status"] or ""),
            last_updates=int(row["last_updates"] or 0),
            last_reboot_required=bool(row["last_reboot_required"]),
            last_reboot_packages=_decode_packages(str(row["last_reboot_packages"] or "")),
        )

    @staticmethod
    def _row_to_log(row: sqlite3.Row, include_output: bool = True) -> RunLogEntry:
        return RunLogEntry(
            id=int(row["id"]),
            batch_id=str(row["batch_id"]),
            alias=str(row["alias"]),
            action=str(row["action"]),
            started_at=str(row["started_at"]),
            finished_at=str(row["finished_at"]),
            duration_sec=float(row["duration_sec"]),
            status=str(row["status"]),
            success=bool(row["success"]),
            updates_found=int(row["updates_found"]),
            upgraded=bool(row["upgraded"]),
            reboot_required=bool(row["reboot_required"]),
            reboot_packages=_decode_packages(str(row["reboot_packages"] or "")),
            packages=_decode_packages(str(row["packages"] if "packages" in row.keys() else "")),
            error_message=str(row["error_message"] or ""),
            output_log=str(row["output_log"] or "") if include_output else "",
        )

    def list_servers(
        self,
        only_enabled: bool = False,
        group_name: str | None = None,
    ) -> list[ServerTarget]:
        """Return saved servers ordered by creation order, optionally filtered."""
        clauses: list[str] = []
        params: list[object] = []
        if only_enabled:
            clauses.append("enabled = 1")
        if group_name and group_name.strip():
            clauses.append("LOWER(group_name) = LOWER(?)")
            params.append(group_name.strip())

        sql = "SELECT * FROM servers"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id ASC"
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [self._row_to_server(r) for r in rows]

    def list_groups(self) -> list[str]:
        """Return all configured group names sorted alphabetically."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT name FROM groups ORDER BY name COLLATE NOCASE ASC"
            ).fetchall()
        return [str(r["name"]) for r in rows if str(r["name"] or "").strip()]

    def list_group_counts(self) -> list[tuple[str, int]]:
        """Return (group_name, server_count) pairs for all groups."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT g.name AS name, COUNT(s.id) AS cnt
                FROM groups g
                LEFT JOIN servers s ON LOWER(s.group_name) = LOWER(g.name)
                GROUP BY g.id, g.name
                ORDER BY g.name COLLATE NOCASE ASC
                """
            ).fetchall()
        return [(str(r["name"]), int(r["cnt"])) for r in rows]

    def add_group(self, name: str) -> str:
        """Create a new server group."""
        clean = (name or "").strip()
        if not clean:
            raise ValueError("Group name is required.")
        if clean.lower() == "all groups":
            raise ValueError("'All Groups' is a reserved filter name.")

        with closing(self._connect()) as conn:
            try:
                with conn:
                    conn.execute(
                        "INSERT INTO groups (name, created_at) VALUES (?, ?)",
                        (clean, _now_str()),
                    )
                    return clean
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Group '{clean}' already exists.") from exc

    def rename_group(self, old_name: str, new_name: str) -> None:
        """Rename a non-default group and update all matching servers atomically."""
        old_clean = (old_name or "").strip()
        new_clean = (new_name or "").strip()
        if old_clean.lower() == "general":
            raise ValueError("The default 'General' group cannot be renamed.")
        if not new_clean:
            raise ValueError("New group name is required.")
        if new_clean.lower() == "all groups":
            raise ValueError("'All Groups' is a reserved filter name.")

        with closing(self._connect()) as conn:
            try:
                with conn:
                    cur = conn.execute(
                        "UPDATE groups SET name = ? WHERE LOWER(name) = LOWER(?)",
                        (new_clean, old_clean),
                    )
                    if cur.rowcount == 0:
                        raise ValueError(f"Group '{old_clean}' was not found.")
                    conn.execute(
                        "UPDATE servers SET group_name = ? WHERE LOWER(group_name) = LOWER(?)",
                        (new_clean, old_clean),
                    )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Group '{new_clean}' already exists.") from exc

    def delete_group(self, name: str) -> int:
        """Delete a non-default group and move its servers to 'General'."""
        clean = (name or "").strip()
        if clean.lower() == "general":
            raise ValueError("The default 'General' group cannot be deleted.")

        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO groups (name, created_at) VALUES (?, ?)",
                    ("General", _now_str()),
                )
                srv_cur = conn.execute(
                    "UPDATE servers SET group_name = 'General' WHERE LOWER(group_name) = LOWER(?)",
                    (clean,),
                )
                conn.execute("DELETE FROM groups WHERE LOWER(name) = LOWER(?)", (clean,))
                return int(srv_cur.rowcount)

    def add_server(
        self,
        alias: str,
        sudo_password: str = "",
        enabled: bool = True,
        notes: str = "",
        distro: str = "auto",
        group_name: str = "General",
        autoremove: bool = False,
        security_only: bool = False,
        health_check_cmd: str = "",
        pre_update_cmd: str = "",
        exclude_packages: list[str] | None = None,
    ) -> int:
        """Insert a new server with OS-encrypted sudo password."""
        clean_alias = alias.strip()
        if not clean_alias:
            raise ValueError("SSH alias is required.")

        clean_group = (group_name or "").strip() or "General"
        distro_key = get_distro(distro).key
        clean_excludes = parse_exclude_packages(exclude_packages)
        enc_blob = sqlite3.Binary(protect_secret(sudo_password))
        with closing(self._connect()) as conn:
            try:
                with conn:
                    conn.execute(
                        "INSERT OR IGNORE INTO groups (name, created_at) VALUES (?, ?)",
                        (clean_group, _now_str()),
                    )
                    cur = conn.execute(
                        """
                        INSERT INTO servers (
                            alias, sudo_password_enc, distro, group_name,
                            autoremove, security_only, health_check_cmd, pre_update_cmd,
                            exclude_packages, enabled, notes, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_alias,
                            enc_blob,
                            distro_key,
                            clean_group,
                            1 if autoremove else 0,
                            1 if security_only else 0,
                            health_check_cmd.strip(),
                            pre_update_cmd.strip(),
                            _encode_packages(clean_excludes),
                            1 if enabled else 0,
                            notes.strip(),
                            _now_str(),
                        ),
                    )
                    return int(cur.lastrowid)
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Server alias '{clean_alias}' already exists.") from exc

    def update_server(
        self,
        server_id: int,
        alias: str,
        sudo_password: str | None,
        enabled: bool,
        notes: str = "",
        distro: str = "auto",
        group_name: str = "General",
        autoremove: bool = False,
        security_only: bool = False,
        health_check_cmd: str = "",
        pre_update_cmd: str = "",
        exclude_packages: list[str] | None = None,
    ) -> None:
        """Update server fields; preserve existing password if sudo_password is None."""
        clean_alias = alias.strip()
        if not clean_alias:
            raise ValueError("SSH alias is required.")

        clean_group = (group_name or "").strip() or "General"
        distro_key = get_distro(distro).key
        clean_excludes = parse_exclude_packages(exclude_packages)
        with closing(self._connect()) as conn:
            try:
                with conn:
                    conn.execute(
                        "INSERT OR IGNORE INTO groups (name, created_at) VALUES (?, ?)",
                        (clean_group, _now_str()),
                    )
                    if sudo_password is None:
                        conn.execute(
                            """
                            UPDATE servers
                            SET alias = ?, distro = ?, group_name = ?, autoremove = ?,
                                security_only = ?, health_check_cmd = ?, pre_update_cmd = ?,
                                exclude_packages = ?, enabled = ?, notes = ?
                            WHERE id = ?
                            """,
                            (
                                clean_alias,
                                distro_key,
                                clean_group,
                                1 if autoremove else 0,
                                1 if security_only else 0,
                                health_check_cmd.strip(),
                                pre_update_cmd.strip(),
                                _encode_packages(clean_excludes),
                                1 if enabled else 0,
                                notes.strip(),
                                server_id,
                            ),
                        )
                    else:
                        enc_blob = sqlite3.Binary(protect_secret(sudo_password))
                        conn.execute(
                            """
                            UPDATE servers
                            SET alias = ?, sudo_password_enc = ?, distro = ?, group_name = ?,
                                autoremove = ?, security_only = ?, health_check_cmd = ?,
                                pre_update_cmd = ?, exclude_packages = ?, enabled = ?, notes = ?
                            WHERE id = ?
                            """,
                            (
                                clean_alias,
                                enc_blob,
                                distro_key,
                                clean_group,
                                1 if autoremove else 0,
                                1 if security_only else 0,
                                health_check_cmd.strip(),
                                pre_update_cmd.strip(),
                                _encode_packages(clean_excludes),
                                1 if enabled else 0,
                                notes.strip(),
                                server_id,
                            ),
                        )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Server alias '{clean_alias}' already exists.") from exc

    def delete_server(self, server_id: int) -> None:
        """Delete a server by ID."""
        with closing(self._connect()) as conn:
            with conn:
                conn.execute("DELETE FROM servers WHERE id = ?", (server_id,))

    def update_server_last_run(
        self,
        alias: str,
        status: str,
        updates_found: int,
        reboot_required: bool,
        reboot_packages: list[str],
        finished_at: str,
    ) -> None:
        """Persist the latest run summary onto the matching server row."""
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    UPDATE servers
                    SET last_run_at = ?,
                        last_status = ?,
                        last_updates = ?,
                        last_reboot_required = ?,
                        last_reboot_packages = ?
                    WHERE alias = ?
                    """,
                    (
                        finished_at,
                        status,
                        int(updates_found),
                        1 if reboot_required else 0,
                        _encode_packages(reboot_packages),
                        alias,
                    ),
                )

    def import_from_env_if_empty(self, env_path: Path) -> int:
        """Import SSH aliases from .env only when the servers table is empty."""
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM servers").fetchone()
            if row and int(row["cnt"]) > 0:
                return 0

        env_file = Path(env_path)
        if not env_file.exists():
            return 0

        targets = load_targets(env_file)
        imported = 0
        for target in targets:
            try:
                self.add_server(
                    alias=target.alias,
                    sudo_password=target.sudo_password,
                    enabled=True,
                    distro=target.distro,
                )
                imported += 1
            except ValueError:
                continue
        return imported

    def record_run(self, entry: RunLogEntry) -> int:
        """Insert a run log entry and return its new row ID."""
        with closing(self._connect()) as conn:
            with conn:
                cur = conn.execute(
                    """
                    INSERT INTO run_logs (
                        batch_id, alias, action, started_at, finished_at,
                        duration_sec, status, success, updates_found, upgraded,
                        reboot_required, reboot_packages, packages, error_message, output_log
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.batch_id,
                        entry.alias,
                        entry.action,
                        entry.started_at,
                        entry.finished_at,
                        float(entry.duration_sec),
                        entry.status,
                        1 if entry.success else 0,
                        int(entry.updates_found),
                        1 if entry.upgraded else 0,
                        1 if entry.reboot_required else 0,
                        _encode_packages(entry.reboot_packages),
                        _encode_packages(entry.packages),
                        entry.error_message,
                        entry.output_log,
                    ),
                )
                return int(cur.lastrowid)

    def list_recent_logs(
        self,
        alias: str | None = None,
        limit: int = 200,
    ) -> list[RunLogEntry]:
        """Return bounded recent run logs (newest first), optionally filtered by alias."""
        bounded_limit = max(1, min(int(limit), 1000))
        with closing(self._connect()) as conn:
            if alias and alias.strip():
                rows = conn.execute(
                    """
                    SELECT id, batch_id, alias, action, started_at, finished_at,
                           duration_sec, status, success, updates_found, upgraded,
                           reboot_required, reboot_packages, packages, error_message, '' AS output_log
                    FROM run_logs
                    WHERE alias = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (alias.strip(), bounded_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, batch_id, alias, action, started_at, finished_at,
                           duration_sec, status, success, updates_found, upgraded,
                           reboot_required, reboot_packages, packages, error_message, '' AS output_log
                    FROM run_logs
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (bounded_limit,),
                ).fetchall()
        return [self._row_to_log(r, include_output=False) for r in rows]

    def get_log_by_id(self, log_id: int) -> RunLogEntry | None:
        """Fetch a single run log entry including full output_log."""
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM run_logs WHERE id = ?", (int(log_id),)).fetchone()
        if row is None:
            return None
        return self._row_to_log(row, include_output=True)

    def list_logged_aliases(self) -> list[str]:
        """Return distinct sorted aliases that appear in run_logs."""
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT DISTINCT alias FROM run_logs ORDER BY alias ASC").fetchall()
        return [str(r["alias"]) for r in rows]

    def _query_full_logs(self, alias: str | None = None, limit: int = 1000) -> list[RunLogEntry]:
        bounded_limit = max(1, min(int(limit), 5000))
        with closing(self._connect()) as conn:
            if alias and alias.strip():
                rows = conn.execute(
                    "SELECT * FROM run_logs WHERE alias = ? ORDER BY id DESC LIMIT ?",
                    (alias.strip(), bounded_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM run_logs ORDER BY id DESC LIMIT ?",
                    (bounded_limit,),
                ).fetchall()
        return [self._row_to_log(r, include_output=True) for r in rows]

    def prune_logs_older_than(self, days: int) -> int:
        """Delete run logs older than N days and reclaim SQLite space if rows were removed."""
        if days < 0:
            raise ValueError("Retention days must be 0 or greater.")
        cutoff = (datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S")
        with closing(self._connect()) as conn:
            with conn:
                cur = conn.execute("DELETE FROM run_logs WHERE started_at < ?", (cutoff,))
                deleted = int(cur.rowcount)
        if deleted > 0:
            with closing(self._connect()) as vac_conn:
                vac_conn.isolation_level = None
                vac_conn.execute("VACUUM")
        return deleted

    def export_logs_csv(
        self,
        dest_path: Path,
        alias: str | None = None,
        limit: int = 1000,
    ) -> int:
        """Export run logs to a UTF-8 CSV file and return the exported row count."""
        entries = self._query_full_logs(alias=alias, limit=limit)
        out = Path(dest_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "id",
                    "batch_id",
                    "alias",
                    "action",
                    "started_at",
                    "finished_at",
                    "duration_sec",
                    "status",
                    "success",
                    "updates_found",
                    "upgraded",
                    "reboot_required",
                    "reboot_packages",
                    "error_message",
                    "output_log",
                ]
            )
            for e in entries:
                writer.writerow(
                    [
                        e.id,
                        e.batch_id,
                        e.alias,
                        e.action,
                        e.started_at,
                        e.finished_at,
                        e.duration_sec,
                        e.status,
                        int(e.success),
                        e.updates_found,
                        int(e.upgraded),
                        int(e.reboot_required),
                        ", ".join(e.reboot_packages),
                        e.error_message,
                        e.output_log,
                    ]
                )
        return len(entries)

    def export_logs_txt(
        self,
        dest_path: Path,
        alias: str | None = None,
        limit: int = 1000,
    ) -> int:
        """Export run logs to a human-readable UTF-8 text report."""
        entries = self._query_full_logs(alias=alias, limit=limit)
        out = Path(dest_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        blocks: list[str] = []
        for e in entries:
            header = [
                f"=== Run #{e.id} | {e.alias} | {e.action.upper()} | {e.status} ===",
                f"Started: {e.started_at} | Finished: {e.finished_at} | Duration: {e.duration_sec:.2f}s",
                f"Updates: {e.updates_found} | Reboot Required: {'YES' if e.reboot_required else 'No'}",
            ]
            if e.reboot_packages:
                header.append(f"Reboot Packages: {', '.join(e.reboot_packages)}")
            if e.error_message:
                header.append(f"Error: {e.error_message}")
            header.append(e.output_log.rstrip() if e.output_log else "(no output)")
            blocks.append("\n".join(header))
        out.write_text("\n\n".join(blocks) + ("\n" if blocks else ""), encoding="utf-8")
        return len(entries)

    def get_setting(self, key: str, default: str = "") -> str:
        """Read a plain setting value from app_settings."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return default
        return str(row["value"] or "")

    def set_setting(self, key: str, value: str) -> None:
        """Persist a plain setting value into app_settings."""
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO app_settings (key, value, secret_enc)
                    VALUES (?, ?, X'')
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, str(value)),
                )

    def get_secret_setting(self, key: str) -> str:
        """Read and decrypt a secret setting from app_settings."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT secret_enc FROM app_settings WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None or not row["secret_enc"]:
            return ""
        return unprotect_secret(bytes(row["secret_enc"]))

    def export_logs_html(
        self,
        dest_path: Path,
        alias: str | None = None,
        limit: int = 1000,
    ) -> int:
        """Export run logs to a self-contained HTML5 report and return the row count."""
        entries = self._query_full_logs(alias=alias, limit=limit)
        return render_logs_html(entries, dest_path)

    def list_snippets(self) -> list[CommandSnippet]:
        """Return saved Fleet Console command snippets ordered by name."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, name, command, use_sudo FROM command_snippets ORDER BY LOWER(name) ASC"
            ).fetchall()
        return [
            CommandSnippet(
                id=int(r["id"]),
                name=str(r["name"]),
                command=str(r["command"]),
                use_sudo=bool(r["use_sudo"]),
            )
            for r in rows
        ]

    def save_snippet(self, name: str, command: str, use_sudo: bool = False) -> int:
        """Create or update a named Fleet Console command snippet."""
        clean_name = (name or "").strip()
        clean_cmd = (command or "").strip()
        if not clean_name:
            raise ValueError("Snippet name is required.")
        if not clean_cmd:
            raise ValueError("Snippet command is required.")
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO command_snippets (name, command, use_sudo, created_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET
                        command = excluded.command,
                        use_sudo = excluded.use_sudo
                    """,
                    (clean_name, clean_cmd, 1 if use_sudo else 0, _now_str()),
                )
                row = conn.execute(
                    "SELECT id FROM command_snippets WHERE LOWER(name) = LOWER(?)",
                    (clean_name,),
                ).fetchone()
                return int(row["id"]) if row else 0

    def delete_snippet(self, name: str) -> None:
        """Delete a Fleet Console command snippet by name."""
        clean_name = (name or "").strip()
        if not clean_name:
            return
        with closing(self._connect()) as conn:
            with conn:
                conn.execute("DELETE FROM command_snippets WHERE LOWER(name) = LOWER(?)", (clean_name,))

    def set_secret_setting(self, key: str, plaintext: str) -> None:
        """Encrypt and persist a secret setting in app_settings."""
        enc = sqlite3.Binary(protect_secret(plaintext))
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO app_settings (key, value, secret_enc)
                    VALUES (?, '', ?)
                    ON CONFLICT(key) DO UPDATE SET secret_enc = excluded.secret_enc
                    """,
                    (key, enc),
                )
