# Privacy Policy

SSH Server Updater is an offline-first, open-source desktop and CLI utility licensed under MIT.

## Data Collection & Telemetry
- **No Telemetry:** SSH Server Updater does **not** collect, log, track, or transmit usage analytics or personal user data to the maintainers or third-party analytics services.
- **Local Storage Only:** Server aliases, run logs, schedules, and configuration live strictly on your machine inside your local SQLite database (`updater.db`).
- **OS-Native Secret Encryption:** Stored `sudo` passwords and optional webhook URLs/tokens are encrypted using Windows DPAPI, macOS Keychain, or Linux Secret Service (`libsecret`).

## Network Communication
The application makes outbound network requests **only** for:
1. SSH connections to servers configured by the user (`ssh` CLI).
2. Optional check for newer releases via the public GitHub Releases API (`https://api.github.com/repos/el7ossiney/SSH-Server-Updater/releases/latest`).
3. Optional user-configured HTTPS webhooks (Discord, Slack, or Telegram) when explicitly enabled in **Settings**.
