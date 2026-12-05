# SSH Server Updater

[![CI](https://github.com/el7ossiney/SSH-Server-Updater/actions/workflows/ci.yml/badge.svg)](https://github.com/el7ossiney/SSH-Server-Updater/actions/workflows/ci.yml)

A modern, cross-platform desktop & CLI updater (Tkinter + SQLite + OpenSSH) for managing updates, security patches, health checks, and reboot detection across multiple Linux servers using your existing `~/.ssh/config` aliases.

## Features (v2.0.0)

- **Cross-Platform Secret Security**: Stores `sudo` passwords and webhook tokens encrypted with **Windows DPAPI** on Windows, **macOS Keychain** on macOS, or **libsecret (`secret-tool`)** on Linux.
- **Headless CLI & Scheduling**: Run automated checks/updates without opening the UI (`--headless --check-only --group Production --notify`) from Windows Task Scheduler or cron.
- **Security Updates Only & Post-Update Health Checks**: Per-server options to install security updates only and run a post-update verification command (e.g. `systemctl is-active nginx`).
- **Notifications & Webhooks**: Desktop notifications plus **Discord**, **Slack**, and **Telegram** webhook alerts (configurable in **Settings**, with "notify only on failure or reboot" support).
- **In-App Update Checker**: Checks GitHub Releases on launch and shows a non-intrusive badge when a newer version is available.
- **Modern Dark UI**: Navigation sidebar, live KPI cards, draggable panes, server groups (**Groups**), **Test Connection**, **Import SSH Config**, **Check Only**, **Run Selected**, parallel workers, and **Logs History** with CSV/TXT export and retention cleanup.
- **Multi-Distribution Support**: Auto-detect, Ubuntu/Debian (`apt`), Fedora/RHEL/Rocky/Alma (`dnf`), CentOS Legacy (`yum`), Arch (`pacman`), openSUSE/SLES (`zypper`), and Alpine (`apk`).
- **Pre-flight Disk Check & Clean Shutdown**: Checks `/` and `/boot` free space before upgrading and terminates all active SSH processes immediately when closed.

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

# Run a single server alias
python main.py --headless --alias web1
```

Works identically with the compiled executable (`SSH-Server-Updater.exe --headless ...`).

## Windows SmartScreen & Code Signing

The Windows installer (`SSH-Server-Updater-Setup.exe`) is built automatically on GitHub Actions without a commercial code-signing certificate, so Windows Defender SmartScreen will show *"Windows protected your PC"* until the binary is signed with a trusted certificate (or builds reputation):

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
├── ssh_updater/
│   ├── __init__.py              # Version & path helpers
│   ├── domain/
│   │   ├── models.py            # Dataclasses (ServerTarget, ServerRunResult, RunLogEntry)
│   │   └── distros.py           # Distro scripts, security filters, disk preflight
│   ├── infrastructure/
│   │   ├── db_store.py          # SQLite persistence & migrations
│   │   ├── env_loader.py        # Legacy .env target loader
│   │   ├── notifier.py          # Desktop notifications & Discord/Slack/Telegram webhooks
│   │   ├── secret_box.py        # DPAPI (Windows), Keychain (macOS), libsecret (Linux)
│   │   ├── ssh_config_parser.py # ~/.ssh/config alias discovery
│   │   ├── ssh_runner.py        # OpenSSH process execution & secret scrubbing
│   │   └── update_checker.py    # GitHub Releases version checker
│   ├── application/
│   │   ├── batch_runner.py      # Shared parallel worker pool & SQLite log writer
│   │   └── cli.py               # Headless CLI argument parser & runner
│   └── ui/
│       ├── app.py               # Tkinter desktop application & navigation
│       ├── dialogs.py           # Modal dialogs (Server, Groups, Import, Settings)
│       └── theme.py             # Color palette & ttk styles
└── tests/
    └── test_updater.py          # Unit test suite
```

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
