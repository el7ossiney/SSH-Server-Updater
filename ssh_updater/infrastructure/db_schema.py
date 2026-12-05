"""SQLite schema DDL, column migrations, and default Fleet Console snippet seeding."""

import sqlite3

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
    tls_endpoints TEXT NOT NULL DEFAULT '',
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
    distro TEXT NOT NULL DEFAULT '',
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

CREATE TABLE IF NOT EXISTS health_alert_state (
    alias TEXT PRIMARY KEY,
    last_severity TEXT NOT NULL,
    last_notified_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS health_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alias TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    success INTEGER NOT NULL,
    os_name TEXT NOT NULL DEFAULT '',
    kernel TEXT NOT NULL DEFAULT '',
    uptime TEXT NOT NULL DEFAULT '',
    disk_used_pct INTEGER NOT NULL DEFAULT -1,
    disk_free TEXT NOT NULL DEFAULT '',
    mem_used_pct INTEGER NOT NULL DEFAULT -1,
    mem_summary TEXT NOT NULL DEFAULT '',
    load_avg TEXT NOT NULL DEFAULT '',
    ssl_min_days INTEGER,
    ssl_summary TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_run_logs_alias_id ON run_logs (alias, id DESC);
CREATE INDEX IF NOT EXISTS idx_run_logs_started_at ON run_logs (started_at DESC);
CREATE INDEX IF NOT EXISTS idx_health_logs_alias_id ON health_logs (alias, id DESC);
"""

_SERVER_MIGRATIONS = (
    ("distro", "ALTER TABLE servers ADD COLUMN distro TEXT NOT NULL DEFAULT 'auto'"),
    ("group_name", "ALTER TABLE servers ADD COLUMN group_name TEXT NOT NULL DEFAULT 'General'"),
    ("autoremove", "ALTER TABLE servers ADD COLUMN autoremove INTEGER NOT NULL DEFAULT 0"),
    ("security_only", "ALTER TABLE servers ADD COLUMN security_only INTEGER NOT NULL DEFAULT 0"),
    ("health_check_cmd", "ALTER TABLE servers ADD COLUMN health_check_cmd TEXT NOT NULL DEFAULT ''"),
    ("pre_update_cmd", "ALTER TABLE servers ADD COLUMN pre_update_cmd TEXT NOT NULL DEFAULT ''"),
    ("exclude_packages", "ALTER TABLE servers ADD COLUMN exclude_packages TEXT NOT NULL DEFAULT ''"),
    ("tls_endpoints", "ALTER TABLE servers ADD COLUMN tls_endpoints TEXT NOT NULL DEFAULT ''"),
)

DEFAULT_SNIPPETS = (
    ("Uptime & Load", "uptime", 0),
    ("Disk Usage", "df -h / /boot 2>/dev/null || df -h /", 0),
    ("Memory Usage", "free -h", 0),
    ("Failed Systemd Units", "systemctl --failed --no-pager", 0),
)


def init_schema(conn: sqlite3.Connection, now_str: str) -> None:
    """Create tables, apply additive column migrations, and seed groups & snippets."""
    with conn:
        conn.executescript(SCHEMA_SQL)
        cols = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(servers)").fetchall()
        }
        for col_name, ddl in _SERVER_MIGRATIONS:
            if col_name not in cols:
                conn.execute(ddl)

        log_cols = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(run_logs)").fetchall()
        }
        if "packages" not in log_cols:
            conn.execute("ALTER TABLE run_logs ADD COLUMN packages TEXT NOT NULL DEFAULT ''")
        if "distro" not in log_cols:
            conn.execute("ALTER TABLE run_logs ADD COLUMN distro TEXT NOT NULL DEFAULT ''")

        conn.execute(
            "INSERT OR IGNORE INTO groups (name, created_at) VALUES (?, ?)",
            ("General", now_str),
        )
        existing_groups = conn.execute(
            "SELECT DISTINCT group_name FROM servers WHERE TRIM(group_name) <> ''"
        ).fetchall()
        for row in existing_groups:
            conn.execute(
                "INSERT OR IGNORE INTO groups (name, created_at) VALUES (?, ?)",
                (str(row["group_name"]).strip(), now_str),
            )

        snip_count = conn.execute("SELECT COUNT(*) AS cnt FROM command_snippets").fetchone()
        if snip_count and int(snip_count["cnt"]) == 0:
            for name, cmd, use_sudo in DEFAULT_SNIPPETS:
                conn.execute(
                    "INSERT OR IGNORE INTO command_snippets (name, command, use_sudo, created_at) VALUES (?, ?, ?, ?)",
                    (name, cmd, use_sudo, now_str),
                )
