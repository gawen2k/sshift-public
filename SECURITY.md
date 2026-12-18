# Security Policy

## Reporting a Vulnerability

S.SHIFT (SSHIFT) handles SSH connections, SFTP sessions, and optional browser terminals.
Because security flaws can directly impact remote hosts, please **do not report security vulnerabilities through public GitHub issues**.

Instead, please report vulnerabilities privately via GitHub's **Private Vulnerability Reporting** ("Report a vulnerability" under the **Security** tab of this repository).

Please include:

- A clear description of the issue and potential impact
- Steps to reproduce (using redacted or mock hostnames, never real credentials or private keys)
- Any suggested mitigation or fix, if you have one

## Scope and Security Boundaries

- **Local mode** binds to `127.0.0.1` (loopback) and relies on your local OpenSSH configuration and `known_hosts` verification. Do not expose local mode to untrusted networks.
- **Hosted mode** requires an HTTPS reverse proxy, external state storage, and strong installation-specific secrets (`SSHIFT_AUTH_SECRET`, `SSHIFT_CREDENTIAL_KEY`).
- **Per-folder edit permissions** guard destructive file operations in the UI, while OS-level isolation remains the responsibility of the remote SSH account, filesystem permissions, and optional SFTP chroot.
- **Web terminal** is opt-in per server and grants the full shell permissions of the remote SSH user.

## Supported Versions

Security fixes are applied to the latest default branch (`main`).
