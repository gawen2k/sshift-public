# Set up SSHIFT with an AI assistant

English · [한국어](llm-setup.ko.md)

Use this guide to give the user commands and verification steps for their environment.
If the assistant cannot access the repository, share this page and the [README](../README.md).

> I want to set up SSHIFT from scratch. Read the README and `docs/llm-setup.md`.
> Walk me through the installation, SSH configuration, and first connection for my OS
> and intended use. Ask for any missing details that affect which steps I should follow.

## Choose where to run SSHIFT

- For personal use, choose **local mode**. SSHIFT runs on the computer where the
  browser is open. The file server, including an OCI instance, only needs SSH and SFTP.
- For multiple users signing in through a browser, choose **hosted mode**. Identify
  which host runs the app and which host stores the files. The app host needs a domain,
  an HTTPS proxy, Resend email delivery, and persistent storage.
- Check the OS and version, shell, Python, and OpenSSH. Confirm the SSH alias or host
  and username, any nonstandard port or jump host, and the remote folder as needed.
  For hosted mode, also ask about the domain, proxy, and email delivery setup.
- Keep private keys, passwords, API keys, and one-time codes out of chat. Confirm
  the intended connection and scope before reusing existing cloud credentials or configuration.

## Local mode

1. On Linux, check `python3.12 --version`, `ssh -V`, and `git --version`.
   Use Python 3.12 or later. Adjust the interpreter command if your version differs.
   Use installation commands appropriate to the Linux distribution.
2. Clone the SSHIFT repository you have access to and run these commands from its root.

   ```sh
   python3.12 -m venv .venv
   .venv/bin/python -m pip install .
   .venv/bin/sshift --mode local --port 8765
   ```

3. Open `http://127.0.0.1:8765` on the same computer. If it does not load, check the
   startup log and whether the port is in use. If you change the port, update the browser URL.
4. Confirm the existing SSH connection works under the same OS user. Configure nonstandard
   ports or jump hosts in the OpenSSH host alias. Verify a new host key fingerprint through
   a trusted channel before accepting it. Investigate unexpected key changes before reconnecting.
5. Enter the SSH alias or `user@host` and the absolute remote folder path. Run the connection
   check (**Check Connection**), then open the file browser (**Browse Files**). Start with directory listing
   and a test download. If you need to verify writes, use a new file in an approved test folder.
6. Visit `/vault` in the local app to use encrypted connection files. Store `.sshift` files
   securely. Their passphrases cannot be recovered.

## Hosted mode

Install SSHIFT on a Linux app host with a dedicated service user. Keep the state directory
and environment file outside the repository. Give the service user exclusive read and write
access to the state directory and restrict access to the environment file to the service
user or administrator. Run one instance bound to loopback. On the file server, you can
restrict inbound SSH to approved connections from the app host.

Use the variables below from [WebSettings](../src/sshift/web_settings.py). Generate or obtain
secrets on the installation host and store them directly in the protected environment file.

| Variable | Value |
|---|---|
| `SSHIFT_STATE_DIR` | An absolute path outside the repository, writable by the service user |
| `SSHIFT_PUBLIC_ORIGIN` | The public HTTPS origin on the default HTTPS port, without a path or trailing slash |
| `SSHIFT_ADMIN_EMAIL` | The initial administrator's email. Sign up with this address and verify the one-time code |
| `SSHIFT_AUTH_SECRET` | A unique random authentication secret of at least 32 bytes |
| `SSHIFT_CREDENTIAL_KEY` | A unique Fernet key for this installation |
| `SSHIFT_RESEND_API_KEY` | A Resend API key authorized to send from the configured domain |
| `SSHIFT_EMAIL_FROM` | A sender address on a domain verified in Resend |
| `SSHIFT_PROXY_MODE` | `forwarded` when a local reverse proxy sets the client IP, or `cloudflare` for a trusted Cloudflare connector setup |
| `SSHIFT_SSH_ALLOWED_PRIVATE_IPS` | Optional comma-separated list of individual private IPs approved for SSH |

Generate fresh values for a new installation from a private configuration directory outside
the repository. Set `sshift_python` to the absolute path of the virtual environment's
Python. The following commands write the values to files without printing them.

```sh
umask 077
set -C
sshift_python=/path/to/sshift/.venv/bin/python
"$sshift_python" -c 'import secrets; print(secrets.token_urlsafe(48))' > auth-secret
"$sshift_python" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())' > credential-key
```

Protect these copies after transferring the values to the service environment.
For a recovery or migration, preserve the existing state and keys together.

1. In the service manager, configure the dedicated user, working directory, protected
   environment file, and command `.venv/bin/sshift --mode hosted --port 8766`. Plan where
   to back up the app and its state. Adapt the service and restart settings to the system.
2. Route traffic from the HTTPS proxy on the same host to the app. For an internet-facing
   Nginx proxy in `forwarded` mode, use the following routing example. Set up DNS, a valid
   certificate, and HTTP-to-HTTPS redirection for your domain.

   ```nginx
   # In the http context
   map $http_upgrade $sshift_connection_upgrade {
       default upgrade;
       ''      close;
   }

   # Inside the TLS-enabled server block
   location / {
       proxy_pass http://127.0.0.1:8766;
       proxy_http_version 1.1;
       proxy_set_header Host sshift.example.com;
       proxy_set_header X-Forwarded-Proto https;
       proxy_set_header X-Forwarded-For $remote_addr;
       proxy_set_header Upgrade $http_upgrade;
       proxy_set_header Connection $sshift_connection_upgrade;
   }
   ```

   Replace `Host` with the hostname in the configured origin and verify certificate coverage.
   Set one client IP header at the trusted proxy, without appending values sent by visitors.
   In Cloudflare mode, accept a single `CF-Connecting-IP` value through trusted ingress.
   Set request size, buffering, and time limits according to the file transfers you allow.
3. Check `https://sshift.example.com/api/health`, replacing the example domain. In the
   browser, sign up as the administrator, verify email delivery and login, add an SSH site,
   and list its files. Use a remote account with the required file permissions and a host
   public key verified through a trusted channel. Check the WebSocket connection if you
   will use the browser terminal.
4. Restart the service and confirm that state persists. Back up the database and retain
   the authentication and encryption keys in protected storage. Use the service manager
   for standard restarts. The in-app administrator restart requires a separate integration.

## Troubleshooting

| Symptom | What to check |
|---|---|
| Installation fails | Python version, active virtual environment, and the first package installation error |
| SSH times out | Connection source, target port, OCI security lists or NSGs, routes, and remote firewall |
| SSH authentication or host key error | Local OpenSSH configuration and agent or hosted site key, plus the independently verified server fingerprint |
| Directory listing fails | SFTP subsystem, absolute remote path, symbolic links, and account permissions |
| Listing works but writes fail | Remote account write access and the SSHIFT edit permission for that folder |
| Hosted requests return 403 or 502 | Origin, proxy Host header, forwarded protocol, proxy mode, and loopback app status |
| One-time code does not arrive | Resend domain verification, sender and API key permissions, inbox, and delivery status |
| Hosted transfers or terminal disconnect | Proxy body size and time limits, and WebSocket upgrade forwarding |

Redact secrets, real host addresses, and remote paths before sharing logs. Report package
installation, browser access, and SSH verification as separate checks.
