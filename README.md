# S.SHIFT (SSHIFT)

English · [한국어](README.ko.md)

> **Shift your SSH file workflow into the browser.**

**S.SHIFT** (**SSH + SHIFT**) is a browser-based SSH file manager that runs on your computer. It uses OpenSSH and SFTP to browse remote directories, edit files, and transfer data—with no extra setup on the remote server beyond SSH and SFTP.

## Why I built SSHIFT

I managed servers on Oracle Cloud Infrastructure (OCI) over SSH. Navigating directories, opening a file to edit it, and typing transfer commands each time I needed to move a file between my computer and the server got tedious.

I built SSHIFT to make remote files feel as accessible as files in a desktop file manager. I can open a remote folder in the browser, edit a file in place, or transfer it using my existing SSH setup.

I built S.SHIFT through vibe coding, using AI to turn that idea into a working app.

Originally, I planned to offer SSHIFT as a hosted web service so anyone could use it easily. However, handling users' SSH connections and keys on a third-party server can introduce unnecessary security risks for users, so I decided to open-source the entire project instead—allowing you to run it directly on your own computer or self-host it under your own control.

## Screenshots

The examples below use mock SSH targets and sample files.

### Local connection check
Verify your existing OpenSSH target and remote folder path in read-only mode before opening the explorer.

![Local SSH connection diagnostics](docs/images/local-connect.png)

### File explorer
Browse remote directories, inspect storage usage, sort or search entries, and drag-and-drop files to upload.

![Remote file explorer](docs/images/file-explorer.png)

### In-browser text editor
Edit UTF-8 text files up to 1 MiB directly in the browser with conflict checks before saving.

![In-browser text editor](docs/images/text-editor.png)

### Server resource monitor & web terminal
Check live CPU, memory, disk, and network usage, or open an integrated web terminal when enabled.

![Server resource monitor](docs/images/server-metrics.png)

![Integrated web terminal](docs/images/web-terminal.png)

## Set up SSHIFT with an AI assistant

Share the [AI setup guide](docs/llm-setup.md) with your assistant. It includes a prompt you can copy and covers local installation, hosted deployment, and first-connection checks.

## Run locally

You need Linux, Python 3.12 or later, and an OpenSSH client. The remote server must support SFTP.

From the repository root, create a virtual environment, install SSHIFT, and start it.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/sshift
```

1. Open [the local app](http://127.0.0.1:8765) in your browser. Use `--port 9000` to choose a different port.
2. Enter an existing SSH host alias or `user@host`, along with the absolute path to the remote folder.
3. Run the connection check (**Check Connection**) and open the file browser (**Browse Files**). Use the **EN / 한국어** switcher in the header to change the UI language at any time. For an unrecognized host key, verify the server fingerprint through a trusted channel before adding it to OpenSSH.

## Work with files

- Upload and download files, or create directories.
- Edit UTF-8 text files up to 1 MiB. SSHIFT checks whether the original changed before saving.
- To overwrite, delete, move, or rename entries, enable editing for the relevant folder. Subfolders require their own permission.
- Create or open an encrypted `.sshift` connection file in the [local vault](http://127.0.0.1:8765/vault). Its passphrase cannot be recovered.

## Security and hosted mode

Local mode binds to the loopback address. Keep it off external networks because it can control authenticated SSH sessions. The selected root limits navigation in the app. To enforce access on the server, use a dedicated SSH account, filesystem permissions, and an SFTP chroot where appropriate.

Hosted mode adds email authentication and SSH connection profiles per account. It requires an HTTPS reverse proxy, a mail provider configuration, encryption keys, and a state directory outside the repository. See the [hosted setup guide](docs/llm-setup.md#hosted-mode) and [WebSettings](src/sshift/web_settings.py). The examples use placeholder domains. Service units and the integration for administrator-initiated restarts are deployment-specific.

## Development and tests

Install Node.js and run the tests in the virtual environment created above. Tests use temporary state and mocked SSH responses.

```bash
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest
```

## More projects

SSHIFT is one of several projects built through vibe coding. You can see more projects and updates at [motisoft.net](https://motisoft.net).

For general inquiries, email [motisoft26@gmail.com](mailto:motisoft26@gmail.com).

## License

SSHIFT is distributed under the [MIT License](LICENSE). You may use it commercially, modify it, and redistribute it. Include the copyright and license notices with copies or substantial portions of the software.

The terminal includes [xterm.js](src/sshift/static/vendor/xterm/LICENSE-xterm) and [FitAddon](src/sshift/static/vendor/xterm/LICENSE-addon-fit).
