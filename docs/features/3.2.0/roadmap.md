# SSH Server Updater — v3.2.0 Features & Roadmap

> Planned improvements for `v3.2.0` (Python standard library + OpenSSH only, zero external pip dependencies).

---

## Tier 1 — High Daily Operational Value

- [x] **1. Alert Deduplication, Recovery & Configurable Health Thresholds**
  - **Thresholds & Cooldown in Settings:** Make `Disk %` (`85/95`), `RAM %` (`90/95`), `SSL days` (`14/3`), and `Alert Cooldown (minutes)` configurable via `ssh_updater/domain/health.py`, `app_settings`, and `SettingsDialog`.
  - **Incident State & Recovery Alerts:** Track per-server alert state (`health_alert_state` SQLite table in `db_schema.py` / `db_store.py`) so `--health-check --notify` alerts once per incident (or after cooldown) and emits a **`Recovered`** notification when a server returns to `Healthy`.

- [x] **2. Docker Quick Monitor (`DockerDialog`)**
  - **Domain & Scripts (`ssh_updater/domain/docker.py`):** Single-line POSIX `sh` probes (no single quotes) checking `command -v docker` (`__NO_DOCKER__` fallback), `docker ps -a --format` (name, image, state, status/health), `docker logs --tail 50 <container>`, and `docker restart <container>` with strict container name allowlist validation (`^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`).
  - **Runner & UI (`ssh_runner.py`, `ui/dialogs/docker_dialog.py`):** Right-click context menu (`Inspect Docker...`) and `HealthView` toolbar button opening `DockerDialog` with container table, 50-line log viewer + Copy, and confirmed container restart.

- [x] **3. Quick File Push / Pull via SCP (`FileTransferDialog`)**
  - **Infrastructure (`ssh_updater/infrastructure/scp_runner.py`):** Use built-in OpenSSH `scp` (`-B`, `-o ConnectTimeout=...`, `-o StrictHostKeyChecking=accept-new`) with strict alias and path validation, secret/output scrubbing, and `cancel_event` support.
  - **Parallel Push & Pull UI (`ui/dialogs/file_transfer_dialog.py`):** Push a local file/script to one or multiple selected servers in parallel, or pull a remote file/log to local disk from the context menu or toolbar.

---

## Tier 2 — Security Posture & Observability

- [x] **4. Security Posture Audit Snapshot (`SecurityAuditDialog` + `--security-audit`)**
  - **Read-Only Audit (`ssh_updater/domain/security_audit.py`):** Single-line POSIX audit collecting firewall state (`ufw` / `firewalld`), listening TCP/UDP ports (`ss -tulnp`), sensitive `sshd_config` directives (`PermitRootLogin`, `PasswordAuthentication`), `fail2ban` status, and recent failed SSH login count.
  - **UI & CLI (`ui/dialogs/security_audit_dialog.py`, `cli.py`):** Table view with risk highlighting, CSV/HTML export, and `--headless --security-audit --json`.

- [x] **5. Health Trend History (`health_logs` in SQLite)**
  - **Persistence (`db_schema.py`, `db_store.py`):** Store `ServerHealthSnapshot` records in `health_logs` (with `prune_health_logs_older_than` retention cleanup).
  - **Trend Indicators (`ui/views/health_view.py`):** Display Disk % / RAM % delta indicators (e.g., `+6% over 7d`) and allow viewing recent health history per server.

---

## Tier 3 — Integrations & Fleet Context

- [x] **6. Additional Notification Channels (`Email SMTP` + `Custom JSON Webhook`)**
  - **Notifier (`ssh_updater/infrastructure/notifier.py`):** Add `smtp` using stdlib `smtplib` + `email.message.EmailMessage` (STARTTLS/SSL, encrypted SMTP password via `secret_box.py`) and `custom_webhook` for generic HTTPS JSON POST payloads (`n8n`, `Gotify`, `ntfy`, `Microsoft Teams`).
  - **Settings UI (`ui/dialogs/settings_dialog.py`):** Provider fields + `Send Test Alert` support.

- [x] **7. SSH Config Metadata & `ProxyJump` Visibility**
  - **Parser (`ssh_updater/infrastructure/ssh_config_parser.py`):** Extend `SshConfigHost` to parse `Port` and `ProxyJump` alongside `HostName` and `User`.
  - **UI & Probe (`import_dialog.py`, `dashboard_view.py`, `ssh_runner.py`):** Show `user@host:port` and `via <ProxyJump>` metadata in import preview, Dashboard server tooltip/status bar, and `Test Connection` details.
