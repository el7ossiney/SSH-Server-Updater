# Code Signing Policy

## Status
- **Status:** Application Submitted — Pending SignPath Foundation approval.
- **Attribution:** Free code signing provided by [SignPath.io](https://signpath.io/), certificate by **SignPath Foundation**.
- *Note: Releases prior to SignPath Foundation approval are unsigned and verified via `SHA256SUMS.txt`.*

## Scope
Only official Windows production release artifacts compiled transparently via GitHub Actions are submitted for signing:
- `SSH-Server-Updater-Setup.exe` (and bundled `SSH-Server-Updater.exe` built from source in `.github/workflows/release.yml`).

Unofficial local developer builds and third-party components are out of scope.

## Build & Signing Process
1. **Reproducible CI Build:** Binaries are built strictly on GitHub-hosted runners from public repository `el7ossiney/SSH-Server-Updater` (`.github/workflows/release.yml`).
2. **HSM Protection:** Private keys reside exclusively inside SignPath Hardware Security Modules (HSM); no maintainer possesses the signing key.
3. **Human Review:** Release signing requests require explicit approval by an authorized project approver with Multi-Factor Authentication (MFA) enabled on GitHub and SignPath.

## Team Roles
- **Committer, Reviewer & Signing Approver:** `@el7ossiney` (MFA enabled).

## Incident Response
If a workflow, artifact, or maintainer account is suspected of compromise, publishing will be halted immediately and SignPath Foundation will be contacted to investigate and revoke affected certificates if required.
