# SSH Server Updater

[![CI](https://github.com/el7ossiney/SSH-Server-Updater/actions/workflows/ci.yml/badge.svg)](https://github.com/el7ossiney/SSH-Server-Updater/actions/workflows/ci.yml)

A modern, cross-platform desktop & CLI updater (Tkinter + SQLite + OpenSSH) for managing updates, security patches, health checks, and reboot detection across multiple Linux servers using your existing `~/.ssh/config` aliases.

## Features (v3.2.0)

- **Configurable SSH Timeouts, Keepalive & Smart Retries**: Tune `ConnectTimeout`, `ServerAliveInterval`, and pre-mutation transient network retries while failing fast on auth/sudo/host-key errors.
- **One-Click SSH Terminal & Right-Click Context Menu**: Open native interactive SSH terminals (`wt.exe`, PowerShell, macOS Terminal, Linux terminals) directly from Dashboard, Fleet Console, and Health views.
- **Scheduled Health Alerts, Deduplication & Trend History**: Schedule `--health-check` alerts with configurable Disk/RAM/SSL thresholds, alert deduplication, automatic `Recovered` notifications, and 7-day trend deltas in `health_logs`.
- **Systemd Services, Docker Quick Monitor & SCP File Transfer**: Inspect/restart `systemd` units and Docker containers, view logs, and push/pull files across servers via OpenSSH `scp`.
- **SSL Expiry Monitor & Read-Only Security Posture Audit**: Track Let's Encrypt & custom TLS certificate expiry dates, and run read-only firewall/`sshd_config`/fail2ban/open-port posture audits (`--security-audit`).
- **Package Diff, Rollback Hints & Expanded Notifications**: Inspect `old -> new` package diffs with best-effort rollback hints, send alerts via Custom JSON Webhook or stdlib SMTP Email, and view `~/.ssh/config` ports & `ProxyJump` hops.

- **Fleet Console & Saved Snippets**: Run ad-hoc commands (with optional `sudo`) across groups or multi-selected servers in parallel, manage reusable command snippets in SQLite, and export results.
- **Health & Inventory View**: Collect OS, kernel, uptime, `/` disk usage, RAM %, and load average in parallel across your fleet with warning/critical thresholds and CSV export.
- **Multi-Select Dashboard + Live Search & Status Filters**: Select multiple servers (`Ctrl/Shift+Click`) for batch runs or rolling reboots and filter instantly by keyword or status.
- **Self-Contained HTML Execution Reports**: Generate print-ready, XSS-safe HTML5 audit reports from **Logs History** or `--html-report <path>`.
- **Maintenance Window Guard**: Configure allowed hours and days (including overnight windows) for automatic/headless updates (returns exit code `3` outside window unless `--ignore-maintenance` is passed).
- **Verified In-App Self-Updater**: Detects new GitHub Releases, downloads the platform release artifact and `SHA256SUMS.txt` over HTTPS, verifies the SHA-256 checksum fail-closed, and launches the Windows installer directly.
- **Package Exclude / Hold**: Configure comma-separated packages to exclude/hold per server across `apt`, `dnf`, `yum`, `pacman`, `zypper`, and `apk` with strict name validation.
- **Logs History Package Viewer & Search**: Inspect exact updated/available package lists per run in **Logs History** with live keyword filtering across aliases, statuses, errors, and packages.

- **Built-in OS Scheduler**: Configure recurring headless checks/updates directly from the **Schedule** screen (Windows Task Scheduler or macOS/Linux `crontab`).
- **Canary, Stop-on-Error & Rolling Reboot**: Run the first server alone as a canary (`--canary`), halt queued servers on failure (`--stop-on-error`), and reboot nodes sequentially while waiting for SSH reconnect (`--rolling-reboot`).
- **Pre-Update Hooks & Post-Update Health Checks**: Run a per-server pre-update hook (e.g. backup/maintenance mode), security-only updates, post-update health verification, and store updated package lists in SQLite.
- **Profile Backup & JSON CLI Output**: Export/import non-secret server/group profiles from **Settings** or CLI (`--export-profile` / `--import-profile`), plus machine-readable `--json` output.
- **Cross-Platform Secret Security**: Stores `sudo` passwords and webhook tokens encrypted with **Windows DPAPI** on Windows, **macOS Keychain** on macOS, or **libsecret (`secret-tool`)** on Linux.
- **Notifications & Webhooks**: Desktop notifications plus **Discord**, **Slack**, **Telegram**, **Custom JSON Webhook**, and **SMTP Email** alerts (configurable in **Settings**, with "notify only on failure or reboot", alert deduplication, and `Recovered` notices).
- **In-App Update Checker & Modern Dark UI**: Sidebar navigation, live KPI cards, draggable panes, server **Groups**, **Test Connection**, **Import SSH Config**, **Check Only**, parallel workers, and **Logs History** with CSV/TXT export and retention cleanup.
- **Multi-Distribution Support & Pre-flight Checks**: Auto-detect, Ubuntu/Debian (`apt`), Fedora/RHEL/Rocky/Alma (`dnf`), CentOS Legacy (`yum`), Arch (`pacman`), openSUSE/SLES (`zypper`), and Alpine (`apk`), with `/` & `/boot` free-space checks.

## Requirements

- **OS**: Windows 10/11, macOS, or Linux (with `libsecret-tools` for encrypted secret storage on Linux)
- **Python**: 3.10+ (standard library only — zero `pip` packages required when running from source), or download a prebuilt binary from **Releases**
- **OpenSSH**: `ssh` CLI with aliases configured in `~/.ssh/config`

## Quick Start

1. **Windows**: Download **`SSH-Server-Updater-Setup.exe`** from [Releases](https://github.com/el7ossiney/SSH-Server-Updater/releases) to install into `C:\Program Files\SSH Server Updater` (with Start Menu & Desktop shortcuts), or clone the repository for any OS:
   ```bash
   git clone https://github.com/el7ossiney/SSH-Server-Updater.git
   cd SSH-Server-Updater
   ```
2. Launch the desktop app:
   - Windows: launch **SSH Server Updater** from the Start Menu / Desktop (or from source via **`Launch-SSH-Updater.vbs`**, **`run.bat`**, or `python main.py`)
   - Linux / macOS: run the downloaded binary or `python3 main.py`
3. Click **Import SSH Config** (or **+ Add Server**) to save your SSH aliases and optional `sudo` passwords into `updater.db`:
   - Installed/packaged app data folder:
     - Windows: `%LOCALAPPDATA%\SSH-Server-Updater\updater.db`
     - macOS: `~/Library/Application Support/SSH-Server-Updater/updater.db`
     - Linux: `~/.local/share/ssh-server-updater/updater.db`
   - Running from source: `./updater.db` in the repository directory (or override any mode with `SSH_UPDATER_DATA_DIR`).

## Headless CLI Usage (Task Scheduler / Cron)

```bash
# Dry-run check across Production group with notifications
python main.py --headless --check-only --group Production --notify

# Upgrade all enabled servers in parallel with security updates only
python main.py --headless --security-only --parallel 5 --notify

# Upgrade Production using canary-first, stop-on-error, rolling reboot, HTML report, and JSON output
python main.py --headless --group Production --canary --stop-on-error --rolling-reboot --html-report report.html --json

# Override an enabled maintenance window in an emergency
python main.py --headless --ignore-maintenance

# Export / import non-secret profile JSON
python main.py --headless --export-profile backup.json
python main.py --headless --import-profile backup.json --overwrite-profile

# Run a single server alias
python main.py --headless --alias web1
```

Works identically with the compiled executable (`SSH-Server-Updater.exe --headless ...`).

## Code Signing Policy & Privacy

- **Code Signing:** Free open-source code signing application submitted to **SignPath Foundation** / [SignPath.io](https://signpath.io/). See [CODE_SIGNING_POLICY.md](CODE_SIGNING_POLICY.md) and [PRIVACY.md](PRIVACY.md).
- Until SignPath Foundation approval is active on a release, Windows Defender SmartScreen may display *"Windows protected your PC"*:

1. Click **More info** -> **Run anyway**, **or** run directly from source with `python main.py` (never triggers SmartScreen).
2. Verify the downloaded installer against `SHA256SUMS.txt` attached to every release:
   ```powershell
   Get-FileHash .\SSH-Server-Updater-Setup.exe -Algorithm SHA256
   ```

## Project Structure

```text
SSH-Server-Updater/
├── main.py                      # Single entry point (GUI or --headless CLI)
├── assets/
│   └── app.ico                  # Desktop application icon
├── installer/
│   └── windows/
│       └── SSH-Server-Updater.iss # Inno Setup Windows installer script
├── CODE_SIGNING_POLICY.md       # SignPath Foundation code signing policy
├── PRIVACY.md                   # Local-first privacy statement
├── ssh_updater/
│   ├── __init__.py              # Version & path helpers
│   ├── domain/
│   │   ├── distros.py           # Distro scripts, exclusions, health probe, disk preflight
│   │   ├── docker.py            # Docker container inspection, logs & safe restart scripts
│   │   ├── health.py            # Configurable health thresholds & alert deduplication
│   │   ├── maintenance.py       # Allowed update window validation & overnight logic
│   │   ├── models.py            # Dataclasses (ServerTarget, RunLogEntry, Fleet/Health)
│   │   ├── package_diff.py      # Package diff (old -> new) & rollback command hints
│   │   ├── security_audit.py    # Read-only security posture audit & risk classification
│   │   ├── services.py          # Systemd service inspection, logs, and restart scripts
│   │   └── ssh_config.py        # Configurable SSH timeout, keepalive & retry settings
│   ├── infrastructure/
│   │   ├── db_schema.py         # SQLite schema DDL, migrations & default snippets
│   │   ├── db_store.py          # SQLite persistence, health logs & retention cleanup
│   │   ├── env_loader.py        # Legacy .env target loader
│   │   ├── log_exporters.py     # CSV / TXT / HTML log export adapters
│   │   ├── notifier.py          # Desktop, Discord/Slack/Telegram, Webhook & SMTP email
│   │   ├── profile_io.py        # Non-secret JSON profile export/import
│   │   ├── report_html.py       # Self-contained HTML5 audit report renderer
│   │   ├── scheduler.py         # Windows Task Scheduler & POSIX crontab helper
│   │   ├── scp_runner.py        # OpenSSH SCP parallel file push & pull runner
│   │   ├── secret_box.py        # DPAPI (Windows), Keychain (macOS), libsecret (Linux)
│   │   ├── ssh_config_parser.py # ~/.ssh/config alias, port & ProxyJump discovery
│   │   ├── ssh_parsers.py       # Stream marker parser & transient error classification
│   │   ├── ssh_runner.py        # OpenSSH execution, hooks, services, docker, audit & health
│   │   ├── ssl_checker.py       # TLS & Let's Encrypt certificate expiry checker
│   │   ├── terminal_launcher.py # Cross-platform interactive SSH terminal launcher
│   │   └── update_checker.py    # GitHub Releases version checker, ETag & SHA-256 verifier
│   ├── application/
│   │   ├── batch_runner.py      # Shared parallel workers, fleet, health & audit sweeps
│   │   └── cli.py               # Headless CLI argument parser & runner
│   └── ui/
│       ├── app.py               # Thin Tkinter desktop shell composing views & controllers
│       ├── batch_controller.py  # Batch execution, connection test & rolling reboot flow
│       ├── update_controller.py # Live ETag update bar & verified self-updater
│       ├── theme.py             # Color palette & ttk styles
│       ├── dialogs/             # Server, Groups, Import, Schedule, Services, Docker, SCP, Audit, Settings
│       └── views/               # Dashboard, Fleet Console, Health & Inventory, Logs History
└── tests/
    ├── test_helpers.py          # Shared fake process & CI secret helpers
    ├── test_domain.py           # Domain rules, distros, health, services & package diffs
    ├── test_infrastructure.py   # SQLite, secrets, notifier, scheduler, SSL & terminal launcher
    ├── test_ssh_and_batch.py    # SSH runner, retries, services & batch orchestration
    └── test_cli_and_ui.py       # Headless CLI, maintenance window & desktop UI controllers
```

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
