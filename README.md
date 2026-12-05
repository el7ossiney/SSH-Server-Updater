# SSH Server Updater

A lightweight Windows desktop application (Tkinter + SQLite + Windows OpenSSH) that automates `apt-get update` and conditional `apt-get upgrade` across multiple Debian/Ubuntu servers using your existing `~/.ssh/config` aliases.

## Features

- **SQLite Server Store (`updater.db`)**: Manage multiple SSH aliases in one place with `sudo` passwords encrypted at rest via **Windows DPAPI** (`CryptProtectData` / `CryptUnprotectData` scoped to your Windows user account).
- **Auto-Loop on Launch**: Automatically connects and loops over all enabled servers as soon as the app opens.
- **Conditional Upgrade**: Runs `sudo apt-get update` and checks `apt-get -s upgrade` first:
  - **0 updates found**: skips `apt-get upgrade` and marks the server `Up to date (skipped upgrade)`.
  - **Updates found**: runs `apt-get upgrade -y` non-interactively and streams live output.
- **Reboot Detection & One-Click Reboot**: Checks `/var/run/reboot-required` (and `/var/run/reboot-required.pkgs`) and highlights servers that need a reboot.
- **Run History (`Logs History` tab)**: Persists every update and reboot run in SQLite with timestamps, duration, status, update counts, reboot status, and sanitized full output logs filterable by server.
- **Native OpenSSH Integration**: Uses Windows' built-in `ssh.exe`, so all settings in `~/.ssh/config` (`HostName`, `User`, `Port`, `IdentityFile`, `ProxyJump`, SSH Agent, `known_hosts`) work automatically.
- **Clean Shutdown**: Closing the window immediately terminates any active SSH child process with nothing left running in the background.

## Requirements

- Windows 10 or Windows 11 (uses Windows DPAPI and built-in OpenSSH `ssh.exe`)
- Python 3.10+ (standard library only — no third-party `pip` packages required)
- SSH aliases configured in `%USERPROFILE%\.ssh\config`

## Quick Start

1. Clone the repository:
   ```bash
   git clone https://github.com/el7ossiney/SSH-Server-Updater.git
   cd SSH-Server-Updater
   ```
2. Launch the app by double-clicking **`Launch-SSH-Updater.vbs`** (no console window) or **`run.bat`**, or run:
   ```bash
   python app.py
   ```
3. Click **Add Server** to save your SSH aliases and optional `sudo` passwords into `updater.db`.
   - *(Optional)* You can also copy `.env.example` to `.env` to auto-import aliases on first launch when `updater.db` has no servers yet.

## Security & Privacy

- `sudo` passwords are encrypted with **Windows DPAPI** before being stored in `updater.db` and are scrubbed from terminal logs and stored `run_logs` output.
- `.gitignore` excludes `.env`, `*.db` (`updater.db`), `.venv/`, and local shortcut/cache files so personal servers, secrets, and logs are never committed.

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
