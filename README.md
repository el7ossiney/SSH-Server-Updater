# SSH Server Updater

[![CI](https://github.com/el7ossiney/SSH-Server-Updater/actions/workflows/ci.yml/badge.svg)](https://github.com/el7ossiney/SSH-Server-Updater/actions/workflows/ci.yml)

A lightweight Windows desktop application (Tkinter + SQLite + Windows OpenSSH) that automates package checks and conditional upgrades across multiple Linux servers using your existing `~/.ssh/config` aliases.

## Features

- **Import from `~/.ssh/config`**: Click **Import SSH Config** to discover all `Host` aliases from your OpenSSH config (including `Include` files) and import them in one click.
- **Multi-Distribution Support**: Select a Linux distribution per server (or leave on **Auto-detect**):
  - **Auto-detect** (`auto`)
  - **Ubuntu / Debian** (`apt-get`)
  - **Fedora / RHEL / Rocky / Alma** (`dnf`)
  - **CentOS / RHEL Legacy** (`yum`)
  - **Arch Linux / Manjaro** (`pacman`)
  - **openSUSE / SLES** (`zypper`)
  - **Alpine Linux** (`apk`)
- **Auto-Loop on Launch & Parallel Execution**: Automatically loops over all enabled servers on startup with configurable concurrency (`1`, `2`, `3`, or `5` parallel workers).
- **Check Only (Dry-Run) & Run Selected**: Preview available updates across all servers without installing anything via **Check Only**, or update a single server on demand with **Run Selected**.
- **Conditional Upgrade & Pre-flight Disk Check**:
  - Checks for available updates first and skips upgrading when 0 updates exist.
  - Before installing upgrades, verifies free disk space on `/` (at least 250 MB) and `/boot` (at least 50 MB) and aborts safely if space is critically low.
- **Reboot Detection & One-Click Reboot**: Checks distro-specific reboot indicators (`/var/run/reboot-required`, `needs-restarting -r`, `zypper needs-rebooting`, kernel module mismatch) and highlights servers that need a reboot.
- **SQLite Server Store & Run History (`updater.db`)**: Stores server aliases, Windows DPAPI-encrypted `sudo` passwords, and full run history logs filterable by server.
- **Clean Shutdown**: Closing the window immediately terminates all active SSH child processes with nothing left running in the background.

## Requirements

- Windows 10 or Windows 11 (uses Windows DPAPI and built-in OpenSSH `ssh.exe`)
- Python 3.10+ (standard library only — no third-party `pip` packages required), or download the standalone `.exe` from **Releases**
- SSH aliases configured in `%USERPROFILE%\.ssh\config`

## Quick Start

1. Download `SSH-Server-Updater.exe` from [Releases](https://github.com/el7ossiney/SSH-Server-Updater/releases), or clone the repository:
   ```bash
   git clone https://github.com/el7ossiney/SSH-Server-Updater.git
   cd SSH-Server-Updater
   ```
2. Launch the app by double-clicking **`Launch-SSH-Updater.vbs`** (no console window) or **`run.bat`**, or run:
   ```bash
   python app.py
   ```
3. Click **Import SSH Config** (or **Add Server**) to save your SSH aliases and optional `sudo` passwords into `updater.db`.
   - *(Optional)* You can also copy `.env.example` to `.env` to auto-import aliases on first launch when `updater.db` has no servers yet.

## Security & Privacy

- `sudo` passwords are encrypted with **Windows DPAPI** before being stored in `updater.db` and are scrubbed from terminal logs and stored `run_logs` output.
- `.gitignore` excludes `.env`, `*.db` (`updater.db`), `.venv/`, and local shortcut/cache files so personal servers, secrets, and logs are never committed.

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## Building a Standalone `.exe`

Pushing a version tag (e.g. `v1.0.0`) automatically builds `SSH-Server-Updater.exe` via GitHub Actions and attaches it to a GitHub Release. To build locally:

```bash
pip install pyinstaller
pyinstaller --noconfirm --onefile --windowed --name "SSH-Server-Updater" app.py
```

## License

MIT — see [LICENSE](LICENSE).
