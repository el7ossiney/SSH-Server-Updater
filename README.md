# SSH Server Updater

[![CI](https://github.com/el7ossiney/SSH-Server-Updater/actions/workflows/ci.yml/badge.svg)](https://github.com/el7ossiney/SSH-Server-Updater/actions/workflows/ci.yml)

A modern Windows desktop application (Tkinter + SQLite + Windows OpenSSH) that automates package checks, conditional upgrades, and reboot detection across multiple Linux servers using your existing `~/.ssh/config` aliases.

## Features (v1.1.0)

- **Modern Dark UI**: Navigation sidebar, live KPI summary cards (`Total`, `Up to Date`, `Needs Reboot`, `Failed`), draggable panes, Windows 11 dark titlebar, and a custom `.ico` icon.
- **Server Groups & Filtering**: Click **Groups** to create, rename, or delete groups (`General`, `Production`, `Staging`, `HomeLab`, or custom groups), filter the dashboard, and run **Run All** / **Run Group** or **Check Only** per group.
- **Test Connection**: Verify SSH connectivity, `sudo` authentication, detected OS/distro, and `/` free disk space on any server without modifying packages.
- **Import from `~/.ssh/config`**: Discover all `Host` aliases from your OpenSSH config (including `Include` files) and import them in one click.
- **Multi-Distribution Support**: Select a Linux distribution per server (or leave on **Auto-detect**):
  - **Auto-detect** (`auto`)
  - **Ubuntu / Debian** (`apt-get`)
  - **Fedora / RHEL / Rocky / Alma** (`dnf`)
  - **CentOS / RHEL Legacy** (`yum`)
  - **Arch Linux / Manjaro** (`pacman`)
  - **openSUSE / SLES** (`zypper`)
  - **Alpine Linux** (`apk`)
- **Optional `autoremove`**: Per-server option to remove unused packages/orphans automatically after upgrading.
- **Auto-Loop & Parallel Execution**: Automatically loops over all enabled servers on startup with configurable concurrency (`1`, `2`, `3`, or `5` parallel workers).
- **Check Only (Dry-Run) & Run Selected**: Preview available updates across servers without installing anything via **Check Only**, or update a single server on demand with **Run Selected**.
- **Pre-flight Disk Check**: Verifies free disk space on `/` (>= 250 MB) and `/boot` (>= 50 MB) before installing upgrades and aborts safely if space is critically low.
- **Reboot Detection & One-Click Reboot**: Checks distro-specific reboot indicators (`/var/run/reboot-required`, `needs-restarting -r`, `zypper needs-rebooting`, kernel module mismatch) and highlights servers needing a reboot.
- **SQLite Store, Log Retention & Export (`updater.db`)**: Stores server aliases, Windows DPAPI-encrypted `sudo` passwords, and full run history logs with **Export CSV**, **Export TXT**, and **Clean Old Logs...** retention cleanup.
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
3. Click **Import SSH Config** (or **+ Add Server**) to save your SSH aliases and optional `sudo` passwords into `updater.db`.
   - *(Optional)* You can also copy `.env.example` to `.env` to auto-import aliases on first launch when `updater.db` has no servers yet.

## Windows SmartScreen & Verification

Because `SSH-Server-Updater.exe` is built automatically on GitHub Actions without a commercial code-signing certificate, Windows Defender SmartScreen may show *"Windows protected your PC"* on the first launch:

1. Click **More info** -> **Run anyway**, **or** run directly from source with `python app.py` (no SmartScreen prompt).
2. To verify the downloaded executable matches the official GitHub Actions build, compare its SHA-256 hash against `SHA256SUMS.txt` attached to the release:
   ```powershell
   Get-FileHash .\SSH-Server-Updater.exe -Algorithm SHA256
   ```

## Security & Privacy

- `sudo` passwords are encrypted with **Windows DPAPI** before being stored in `updater.db` and are scrubbed from terminal logs and stored `run_logs` output.
- `.gitignore` excludes `.env`, `*.db` (`updater.db`), `.venv/`, and local shortcut/cache files so personal servers, secrets, and logs are never committed.

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## Building a Standalone `.exe`

Pushing a version tag (e.g. `v1.1.0`) automatically builds `SSH-Server-Updater.exe` via GitHub Actions and attaches it to a GitHub Release. To build locally:

```bash
pip install pyinstaller
pyinstaller --noconfirm --onefile --windowed --icon assets/app.ico --add-data "assets/app.ico;assets" --name "SSH-Server-Updater" app.py
```

## License

MIT — see [LICENSE](LICENSE).
