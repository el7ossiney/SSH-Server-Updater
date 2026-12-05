# SSH Server Updater — v3.1.0 Features & Roadmap

> Track planned and completed improvements for `v3.1.0` locally before releasing.

## Foundation Already Implemented on `main` (Post-`v3.0.1`)
- [x] **SOLID / SRP Modular Refactor**: Split monolithic `app.py`, `dialogs.py`, `db_store.py`, `ssh_runner.py`, and `test_updater.py` into focused views, controllers, parsers, exporters, and split test suites (`49` passing unit tests).
- [x] **Live In-App Update Bar & ETag Polling**: Periodic 90-second GitHub Release check (`UPDATE_POLL_INTERVAL_MS = 90_000`) using `ETag` / `If-None-Match` (`304 Not Modified`) with an instant top banner (`Update Now` / `Dismiss`) and sidebar badge while the app is open.

---

## Tier 1 — High Daily Operational Value
- [x] **Scheduled Health Alerts (`--health-check` CLI + Schedule Integration)**
  - Run parallel Health & Inventory checks via CLI and OS scheduler (`ScheduleDialog`).
  - Send Discord / Slack / Telegram alerts automatically when any server is `Offline`, disk usage `>= 85%`, or RAM usage `>= 90%`.
- [x] **Context Menu + One-Click SSH Terminal (`Open SSH Terminal`)**
  - Right-click context menu on Dashboard, Fleet Console, and Health rows.
  - Launch Windows Terminal / PowerShell / macOS Terminal / Linux Terminal directly connected via `ssh <alias>`, test connection, run server, or copy alias.
- [x] **Services Monitor & Quick Actions**
  - Inspect critical services (`nginx`, `docker`, `postgresql`, `mysql`, `redis`, `supervisor`, etc.) and failed `systemd` units (`systemctl --failed`) across servers.
  - View the last 50 lines of `journalctl -u <service>` and safely restart services with confirmation.

---

## Tier 2 — Production Security & Stability
- [x] **SSL Certificate Expiry Monitor**
  - Check Let's Encrypt certificates (`/etc/letsencrypt/live/*/cert.pem`) or configured TLS endpoints across servers.
  - Display days remaining and flag warning/critical alerts when expiry is `< 14` days away.
- [x] **Package Diff (`old → new`) & Rollback Command Helper**
  - Record exact previous and upgraded versions per package in `Logs History`.
  - Provide a ready-to-copy rollback command hint for troubleshooting problematic upgrades.
- [x] **Auto-Retry on Transient Network Failures & Configurable SSH Timeout**
  - Add configurable `ConnectTimeout` and bounded retries (1–2 attempts) in `Settings` for transient errors (`Connection timed out`), while failing fast on auth/sudo password errors.

---

## Tier 3 — Distribution & Trust
- [ ] **Cut & Publish `v3.1.0` GitHub Release**
  - Bump `APP_VERSION` (`ssh_updater/__init__.py`, `installer/windows/SSH-Server-Updater.iss`, `README.md`), tag `v3.1.0`, and verify cross-platform installers & `SHA256SUMS.txt`.
- [ ] **SignPath Foundation Code Signing**
  - Integrate automated Authenticode signing into `.github/workflows/release.yml` once SignPath organization approval is completed.
