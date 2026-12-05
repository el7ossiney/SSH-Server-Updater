"""SQLite store for SSH server targets (DPAPI-encrypted secrets) and run logs."""

from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3

from distros import get_distro
from env_loader import load_targets
from models import RunLogEntry, ServerTarget
from secret_box import protect_secret, unprotect_secret


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS servers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alias TEXT NOT NULL UNIQUE,
    sudo_password_enc BLOB NOT NULL DEFAULT X'',
    distro TEXT NOT NULL DEFAULT 'auto',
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
    error_message TEXT NOT NULL DEFAULT '',
    output_log TEXT NOT NULL DEFAULT ''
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

    @staticmethod
    def _row_to_server(row: sqlite3.Row) -> ServerTarget:
        enc_blob = bytes(row["sudo_password_enc"] or b"")
        raw_distro = str(row["distro"] or "auto")
        try:
            distro_key = get_distro(raw_distro).key
        except ValueError:
            distro_key = "auto"

        return ServerTarget(
            id=int(row["id"]),
            alias=str(row["alias"]),
            sudo_password=unprotect_secret(enc_blob),
            distro=distro_key,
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
            error_message=str(row["error_message"] or ""),
            output_log=str(row["output_log"] or "") if include_output else "",
        )

    def list_servers(self, only_enabled: bool = False) -> list[ServerTarget]:
        """Return saved servers ordered by creation order."""
        sql = "SELECT * FROM servers"
        if only_enabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id ASC"
        with closing(self._connect()) as conn:
            rows = conn.execute(sql).fetchall()
        return [self._row_to_server(r) for r in rows]

    def add_server(
        self,
        alias: str,
        sudo_password: str = "",
        enabled: bool = True,
        notes: str = "",
        distro: str = "auto",
    ) -> int:
        """Insert a new server with DPAPI-encrypted sudo password."""
        clean_alias = alias.strip()
        if not clean_alias:
            raise ValueError("SSH alias is required.")

        distro_key = get_distro(distro).key
        enc_blob = sqlite3.Binary(protect_secret(sudo_password))
        with closing(self._connect()) as conn:
            try:
                with conn:
                    cur = conn.execute(
                        """
                        INSERT INTO servers (alias, sudo_password_enc, distro, enabled, notes, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (clean_alias, enc_blob, distro_key, 1 if enabled else 0, notes.strip(), _now_str()),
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
    ) -> None:
        """Update server fields; preserve existing password if sudo_password is None."""
        clean_alias = alias.strip()
        if not clean_alias:
            raise ValueError("SSH alias is required.")

        distro_key = get_distro(distro).key
        with closing(self._connect()) as conn:
            try:
                with conn:
                    if sudo_password is None:
                        conn.execute(
                            """
                            UPDATE servers
                            SET alias = ?, distro = ?, enabled = ?, notes = ?
                            WHERE id = ?
                            """,
                            (clean_alias, distro_key, 1 if enabled else 0, notes.strip(), server_id),
                        )
                    else:
                        enc_blob = sqlite3.Binary(protect_secret(sudo_password))
                        conn.execute(
                            """
                            UPDATE servers
                            SET alias = ?, sudo_password_enc = ?, distro = ?, enabled = ?, notes = ?
                            WHERE id = ?
                            """,
                            (clean_alias, enc_blob, distro_key, 1 if enabled else 0, notes.strip(), server_id),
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
                        reboot_required, reboot_packages, error_message, output_log
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                           reboot_required, reboot_packages, error_message, '' AS output_log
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
                           reboot_required, reboot_packages, error_message, '' AS output_log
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
