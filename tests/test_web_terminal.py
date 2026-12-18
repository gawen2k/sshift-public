"""WebSocket PTY terminal API, opt-in boundaries, ticket auth, and lifecycle tests; mock PTY only."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sftp_support import SessionFactory
from starlette.websockets import WebSocketDisconnect

from sshift import app as local_app
from sshift.local_vault import LocalVault
from sshift.ssh_browser import BrowserService
from sshift.ssh_diagnostics import CommandResult
from sshift.ssh_terminal import PtyProcess, TerminalService
from sshift.web_app import create_app
from sshift.web_auth import COOKIE
from sshift.web_sites import SiteConnector
from sshift.web_store import WebStore

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://sshift.example.com"

# Mock interactive PTY script: prints initial size, echoes input lines, reports SIGWINCH size, exits on "quit".
MOCK_PTY_SCRIPT = r"""
import fcntl, os, signal, struct, sys, termios

def winsize():
    rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(0, termios.TIOCGWINSZ, b"\x00" * 8))
    return cols, rows

def on_winch(signum, frame):
    c, r = winsize()
    sys.stdout.write(f"RESIZED:{c}x{r}\n")
    sys.stdout.flush()

signal.signal(signal.SIGWINCH, on_winch)
c, r = winsize()
sys.stdout.write(f"STARTED:{c}x{r}\n")
sys.stdout.flush()
for line in sys.stdin:
    text = line.strip()
    if text == "quit":
        sys.stdout.write("BYE\n")
        sys.stdout.flush()
        sys.exit(0)
    sys.stdout.write(f"ECHO:{text}\n")
    sys.stdout.flush()
"""


async def spawn_mock_pty(command: list[str], cols: int, rows: int) -> PtyProcess:
    return await PtyProcess.spawn([sys.executable, "-u", "-c", MOCK_PTY_SCRIPT], cols, rows)


def _recv_until(ws, needle: str, max_frames: int = 30) -> str:
    buf = ""
    for _ in range(max_frames):
        msg = ws.receive_json()
        if msg.get("type") == "output":
            buf += msg["data"]
            if needle in buf:
                return buf
        elif msg.get("type") == "ping":
            ws.send_json({"type": "pong"})
        elif msg.get("type") in {"exit", "error"}:
            return buf
    return buf


def test_webstore_migrates_v1_sites_with_terminal_disabled_default(tmp_path):
    state_dir = tmp_path / "v1state"
    state_dir.mkdir(mode=0o700)
    db_path = state_dir / "sshift-web.sqlite3"
    db_path.touch(mode=0o600)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE users (
            id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
            epoch INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL, last_login INTEGER
        );
        CREATE TABLE sites (
            id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id), name TEXT NOT NULL,
            host TEXT NOT NULL, port INTEGER NOT NULL, username TEXT NOT NULL, root TEXT NOT NULL,
            host_key TEXT NOT NULL, credential BLOB NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
            enabled INTEGER NOT NULL DEFAULT 1, created INTEGER NOT NULL, updated INTEGER NOT NULL
        );
        INSERT INTO users (id, email, role, created) VALUES ('u1', 'a@example.com', 'admin', 1);
        INSERT INTO sites (id, owner_id, name, host, port, username, root, host_key, credential, created, updated)
        VALUES ('s1', 'u1', 'Old', 'oci.example.com', 22, 'ubuntu', '/srv', 'ssh-ed25519 AAA', X'00', 1, 1);
        PRAGMA user_version=1;
        """
    )
    conn.close()

    store = WebStore(state_dir)
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        row = db.execute("SELECT terminal_enabled FROM sites WHERE id='s1'").fetchone()
        assert row is not None and row[0] == 0


def _make_hosted_client(web, *, terminal_service: TerminalService | None = None):
    runner = AsyncMock(return_value=CommandResult(0, b'SSHIFT_LIST_V1\0{"version":1,"entries":[]}\0', b""))
    sftp_factory = SessionFactory(runner)

    async def fake_resolve(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    async def fake_connect(site, connection):
        return await sftp_factory(connection)

    connector = SiteConnector(
        web.sites,
        resolver=fake_resolve,
        runner=runner,
        terminal_factory=spawn_mock_pty,
    )
    connector.connect = fake_connect  # type: ignore[method-assign]
    app = create_app(
        web.settings,
        sender=web.mail,
        connector=connector,
        clock=lambda: web.now[0],
        terminal_service=terminal_service,
    )
    return app


def _hosted_headers(csrf: str) -> dict[str, str]:
    return {
        "Origin": ORIGIN,
        "X-SSHIFT-CSRF": csrf,
    }


def _ws_headers(token: str, *, origin: str = ORIGIN) -> dict[str, str]:
    return {
        "Host": "sshift.example.com",
        "Origin": origin,
        "Cookie": f"{COOKIE}={token}",
    }


def test_hosted_terminal_optin_pty_io_resize_and_ticket_security(web):
    token, user = web.signup("admin@example.com")
    app = _make_hosted_client(web)
    with TestClient(app, base_url=ORIGIN) as client:
        client.cookies.set(COOKIE, token, domain="sshift.example.com", path="/")
        headers = _hosted_headers(user.csrf)

        # 1. Default site has terminal_enabled=False
        created = client.post("/api/sites", json=web.data, headers=headers)
        assert created.status_code == 200
        site = created.json()["site"]
        assert site["terminal_enabled"] is False
        site_id = site["id"]

        opened = client.post(f"/api/sites/{site_id}/open", json={}, headers=headers)
        assert opened.status_code == 200
        ctx = opened.json()["context"]

        blocked = client.post(
            f"/api/sites/{site_id}/terminal/open",
            json={"context": ctx, "path": "", "cols": 80, "rows": 24},
            headers=headers,
        )
        assert blocked.status_code == 403
        assert blocked.json()["code"] == "terminal_disabled"

        # 2. Enable terminal on site and re-open explorer
        updated_payload = {**web.data, "private_key": "", "passphrase": "", "terminal_enabled": True}
        updated = client.post(f"/api/sites/{site_id}", json=updated_payload, headers=headers)
        assert updated.status_code == 200
        assert updated.json()["site"]["terminal_enabled"] is True

        opened2 = client.post(f"/api/sites/{site_id}/open", json={}, headers=headers)
        assert opened2.status_code == 200
        ctx2 = opened2.json()["context"]

        term_open = client.post(
            f"/api/sites/{site_id}/terminal/open",
            json={"context": ctx2, "path": "sub", "cols": 80, "rows": 24},
            headers=headers,
        )
        assert term_open.status_code == 200
        session_id = term_open.json()["session_id"]
        ticket = term_open.json()["ticket"]

        # 3. Wrong Origin is rejected at WS upgrade
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect(
                f"/api/sites/{site_id}/terminal/ws/{session_id}",
                headers=_ws_headers(token, origin="https://evil.example"),
            ):
                pass
        assert exc_info.value.code == 4403

        # 4. Full interactive PTY session: auth -> ready -> output -> input -> resize -> exit
        with client.websocket_connect(
            f"/api/sites/{site_id}/terminal/ws/{session_id}",
            headers=_ws_headers(token),
        ) as ws:
            ws.send_json({"type": "auth", "ticket": ticket})
            assert ws.receive_json() == {"type": "ready"}
            assert "STARTED:80x24" in _recv_until(ws, "STARTED:80x24")

            ws.send_json({"type": "input", "data": "hello\n"})
            assert "ECHO:hello" in _recv_until(ws, "ECHO:hello")

            ws.send_json({"type": "resize", "cols": 120, "rows": 40})
            assert "RESIZED:120x40" in _recv_until(ws, "RESIZED:120x40")

            ws.send_json({"type": "input", "data": "quit\n"})
            assert "BYE" in _recv_until(ws, "BYE")
            exit_msg = ws.receive_json()
            assert exit_msg["type"] == "exit"
            assert exit_msg["code"] == 0

        # 5. Ticket replay is rejected
        with client.websocket_connect(
            f"/api/sites/{site_id}/terminal/ws/{session_id}",
            headers=_ws_headers(token),
        ) as ws:
            ws.send_json({"type": "auth", "ticket": ticket})
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["code"] == "auth_failed"


def test_hosted_terminal_limits_ticket_expiry_and_idle_timeout(web):
    token, user = web.signup("admin@example.com")
    clock = [100.0]
    tsvc = TerminalService(
        clock=lambda: clock[0],
        idle_timeout=5.0,
        heartbeat_interval=0.05,
        ticket_ttl=30.0,
        owner_limit=2,
    )
    app = _make_hosted_client(web, terminal_service=tsvc)
    with TestClient(app, base_url=ORIGIN) as client:
        client.cookies.set(COOKIE, token, domain="sshift.example.com", path="/")
        headers = _hosted_headers(user.csrf)
        site_id = client.post(
            "/api/sites", json={**web.data, "terminal_enabled": True}, headers=headers
        ).json()["site"]["id"]
        ctx = client.post(f"/api/sites/{site_id}/open", json={}, headers=headers).json()["context"]

        r1 = client.post(
            f"/api/sites/{site_id}/terminal/open",
            json={"context": ctx, "cols": 80, "rows": 24},
            headers=headers,
        )
        r2 = client.post(
            f"/api/sites/{site_id}/terminal/open",
            json={"context": ctx, "cols": 80, "rows": 24},
            headers=headers,
        )
        r3 = client.post(
            f"/api/sites/{site_id}/terminal/open",
            json={"context": ctx, "cols": 80, "rows": 24},
            headers=headers,
        )
        assert r1.status_code == 200 and r2.status_code == 200
        assert r3.status_code == 409
        assert r3.json()["code"] == "terminal_limit"

        # Expire pending tickets by advancing clock past TTL
        clock[0] += 31.0
        with client.websocket_connect(
            f"/api/sites/{site_id}/terminal/ws/{r1.json()['session_id']}",
            headers=_ws_headers(token),
        ) as ws:
            ws.send_json({"type": "auth", "ticket": r1.json()["ticket"]})
            err = ws.receive_json()
            assert err["type"] == "error" and err["code"] == "auth_failed"

        # Active session closes with idle_timeout when clock advances
        r4 = client.post(
            f"/api/sites/{site_id}/terminal/open",
            json={"context": ctx, "cols": 80, "rows": 24},
            headers=headers,
        ).json()
        with client.websocket_connect(
            f"/api/sites/{site_id}/terminal/ws/{r4['session_id']}",
            headers=_ws_headers(token),
        ) as ws:
            ws.send_json({"type": "auth", "ticket": r4["ticket"]})
            assert ws.receive_json() == {"type": "ready"}
            assert "STARTED:80x24" in _recv_until(ws, "STARTED:80x24")
            clock[0] += 10.0
            for _ in range(20):
                msg = ws.receive_json()
                if msg.get("type") == "error":
                    assert msg["code"] == "idle_timeout"
                    break
            else:
                pytest.fail("Expected idle_timeout error frame")


def test_local_direct_and_vault_terminal_boundaries(monkeypatch, web):
    browser = BrowserService(slot=local_app.ssh_slot)
    tsvc = TerminalService(heartbeat_interval=0.05)
    vault = LocalVault(
        browser,
        on_lock=lambda site_id: tsvc.invalidate(site_id=site_id, ws_code=4410, code="session_closed"),
    )
    browser._session_factory = vault.connect
    runner = AsyncMock(return_value=CommandResult(0, b'SSHIFT_LIST_V1\0{"version":1,"entries":[]}\0', b""))
    sftp_factory = SessionFactory(runner)

    async def fake_connect(site, connection):
        return await sftp_factory(connection)

    async def fake_resolve(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    vault.connector.resolver = fake_resolve
    vault.connector.connect = AsyncMock(side_effect=fake_connect)
    vault.connector.terminal_factory = spawn_mock_pty

    monkeypatch.setattr(local_app, "browser", browser)
    monkeypatch.setattr(local_app, "vault", vault)
    monkeypatch.setattr(local_app, "terminals", tsvc)
    monkeypatch.setattr(local_app, "local_terminal_spawn", spawn_mock_pty)

    with TestClient(local_app.app, base_url="http://127.0.0.1") as client:
        token = client.get("/api/ssh/token", headers={"X-SSHIFT-Request": "1"}).json()["token"]
        headers = {"Origin": "http://127.0.0.1", "X-SSHIFT-Token": token}

        # Direct local mode: allow_terminal must be True
        browser._session_factory = sftp_factory
        ctx = client.post(
            "/api/files/open", json={"target": "oci-box", "root": "/srv"}, headers=headers
        ).json()["context"]

        denied = client.post(
            "/api/terminal/open",
            json={"context": ctx, "cols": 80, "rows": 24, "allow_terminal": False},
            headers=headers,
        )
        assert denied.status_code == 403
        assert denied.json()["code"] == "terminal_disabled"

        ok = client.post(
            "/api/terminal/open",
            json={"context": ctx, "cols": 90, "rows": 30, "allow_terminal": True},
            headers=headers,
        )
        assert ok.status_code == 200
        sid = ok.json()["session_id"]
        ticket = ok.json()["ticket"]

        with client.websocket_connect(
            f"/api/terminal/ws/{sid}",
            headers={"Host": "127.0.0.1", "Origin": "http://127.0.0.1"},
        ) as ws:
            ws.send_json({"type": "auth", "ticket": ticket})
            assert ws.receive_json() == {"type": "ready"}
            assert "STARTED:90x30" in _recv_until(ws, "STARTED:90x30")
            ws.send_json({"type": "input", "data": "quit\n"})
            assert "BYE" in _recv_until(ws, "BYE")

        # Vault mode: v1 file without terminal_enabled defaults to False, with True allows terminal
        browser._session_factory = vault.connect
        node = shutil.which("node")
        assert node
        pw = "vault-secret-password"
        env_disabled = json.loads(
            subprocess.run(
                [node, str(ROOT / "tests/server_file_encrypt.cjs"), str(ROOT / "src/sshift/static/server-file.js")],
                input=json.dumps({"data": web.data, "password": pw}),
                capture_output=True, text=True, timeout=10, check=True,
            ).stdout
        )
        env_enabled = json.loads(
            subprocess.run(
                [node, str(ROOT / "tests/server_file_encrypt.cjs"), str(ROOT / "src/sshift/static/server-file.js")],
                input=json.dumps({"data": {**web.data, "terminal_enabled": True}, "password": pw}),
                capture_output=True, text=True, timeout=10, check=True,
            ).stdout
        )

        s_dis = client.post("/api/vault/unlock", json={"file": env_disabled, "password": pw}, headers=headers).json()["site"]
        assert s_dis["terminal_enabled"] is False
        vctx1 = client.post(f"/api/vault/sites/{s_dis['id']}/open", json={}, headers=headers).json()["context"]
        assert client.post(
            "/api/terminal/open",
            json={"context": vctx1, "cols": 80, "rows": 24, "allow_terminal": True},
            headers=headers,
        ).status_code == 403

        s_en = client.post("/api/vault/unlock", json={"file": env_enabled, "password": pw}, headers=headers).json()["site"]
        assert s_en["terminal_enabled"] is True
        vctx2 = client.post(f"/api/vault/sites/{s_en['id']}/open", json={}, headers=headers).json()["context"]
        vopen = client.post(
            "/api/terminal/open", json={"context": vctx2, "cols": 80, "rows": 24}, headers=headers
        )
        assert vopen.status_code == 200

        # Static xterm.js vendor assets are served locally
        for asset in (
            "/static/vendor/xterm/xterm.js",
            "/static/vendor/xterm/xterm.css",
            "/static/vendor/xterm/addon-fit.js",
            "/static/terminal.js",
            "/static/terminal.css",
        ):
            resp = client.get(asset)
            assert resp.status_code == 200
            if asset == "/static/terminal.css":
                assert '.terminal-optin input[type="checkbox"]:checked::after' in resp.text
                assert "padding: 0;" in resp.text
                assert ".terminal-viewport .xterm" in resp.text
                assert "flex: 1 1 0;" in resp.text
                assert "@keyframes sshift-xterm-blink-block" in resp.text
                assert ".xterm-rows.xterm-focus .xterm-cursor.xterm-cursor-block" in resp.text
                assert ".terminal-paste-bar" in resp.text
                assert ".terminal-warning" not in resp.text
        for page in ("/", "/vault"):
            html = client.get(page).text
            assert "terminal-warning" not in html
            assert 'id="terminal-paste"' in html
            assert 'id="terminal-paste-bar"' in html


def test_terminal_large_chunked_paste_over_websocket(web):
    # Model OpenSSH `ssh -tt`, which disables local PTY ECHO/ICANON (raw mode)
    # so kernel echo does not interleave with process output during large pastes.
    raw_pty_script = r"""
import codecs, os, sys, termios

attrs = termios.tcgetattr(0)
attrs[3] &= ~(termios.ECHO | termios.ICANON)
attrs[6][termios.VMIN] = 1
attrs[6][termios.VTIME] = 0
termios.tcsetattr(0, termios.TCSANOW, attrs)
sys.stdout.write("RAW_READY\n")
sys.stdout.flush()
dec = codecs.getincrementaldecoder("utf-8")("replace")
buf = ""
while True:
    raw = os.read(0, 4096)
    if not raw:
        break
    buf += dec.decode(raw)
    while "\n" in buf:
        line, buf = buf.split("\n", 1)
        if line == "quit":
            sys.stdout.write("BYE\n")
            sys.stdout.flush()
            sys.exit(0)
        sys.stdout.write(f"ECHO:{line}\n")
        sys.stdout.flush()
"""

    async def spawn_raw_mock_pty(command: list[str], cols: int, rows: int) -> PtyProcess:
        return await PtyProcess.spawn([sys.executable, "-u", "-c", raw_pty_script], cols, rows)

    token, user = web.signup("admin@example.com")
    runner = AsyncMock(return_value=CommandResult(0, b'SSHIFT_LIST_V1\0{"version":1,"entries":[]}\0', b""))
    sftp_factory = SessionFactory(runner)

    async def fake_resolve(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    async def fake_connect(site, connection):
        return await sftp_factory(connection)

    connector = SiteConnector(
        web.sites,
        resolver=fake_resolve,
        runner=runner,
        terminal_factory=spawn_raw_mock_pty,
    )
    connector.connect = fake_connect  # type: ignore[method-assign]
    app = create_app(
        web.settings,
        sender=web.mail,
        connector=connector,
        clock=lambda: web.now[0],
    )
    with TestClient(app, base_url=ORIGIN) as client:
        client.cookies.set(COOKIE, token, domain="sshift.example.com", path="/")
        headers = _hosted_headers(user.csrf)
        site_id = client.post(
            "/api/sites", json={**web.data, "terminal_enabled": True}, headers=headers
        ).json()["site"]["id"]
        ctx = client.post(f"/api/sites/{site_id}/open", json={}, headers=headers).json()["context"]
        term_open = client.post(
            f"/api/sites/{site_id}/terminal/open",
            json={"context": ctx, "cols": 80, "rows": 24},
            headers=headers,
        ).json()

        with client.websocket_connect(
            f"/api/sites/{site_id}/terminal/ws/{term_open['session_id']}",
            headers=_ws_headers(token),
        ) as ws:
            ws.send_json({"type": "auth", "ticket": term_open["ticket"]})
            assert ws.receive_json() == {"type": "ready"}
            assert "RAW_READY" in _recv_until(ws, "RAW_READY")

            # Send 6 lines totaling >20 KiB as 4 KiB chunks to verify full round-trip without truncation
            lines = [f"L{i:02d}-" + ("가나ab" * 400) for i in range(6)]
            payload = "\n".join(lines) + "\n"
            encoded = payload.encode("utf-8")
            assert len(encoded) > 16384
            # Split cleanly by characters while staying <= 4096 UTF-8 bytes per frame
            chunk = ""
            chunk_bytes = 0
            chunks: list[str] = []
            for ch in payload:
                b = len(ch.encode("utf-8"))
                if chunk_bytes + b > 4096 and chunk:
                    chunks.append(chunk)
                    chunk = ch
                    chunk_bytes = b
                else:
                    chunk += ch
                    chunk_bytes += b
            if chunk:
                chunks.append(chunk)
            for part in chunks:
                ws.send_json({"type": "input", "data": part})

            out = _recv_until(ws, f"ECHO:{lines[-1]}", max_frames=200)
            for line in lines:
                assert f"ECHO:{line}" in out


def test_pty_process_buffers_writes_on_blocking_io(monkeypatch):
    async def scenario() -> None:
        r_fd, w_fd = os.pipe()
        try:
            class DummyProc:
                returncode = 0
                pid = 999999

                async def wait(self) -> int:
                    return 0

            proc = PtyProcess(DummyProc(), w_fd)  # type: ignore[arg-type]
            writes: list[bytes] = []
            attempts = {"n": 0}

            def fake_write(fd: int, data: bytes | memoryview | bytearray) -> int:
                assert fd == w_fd
                attempts["n"] += 1
                raw = bytes(data)
                if attempts["n"] == 1:
                    writes.append(raw[:4])
                    return 4
                if attempts["n"] == 2:
                    raise BlockingIOError()
                writes.append(raw)
                return len(raw)

            monkeypatch.setattr("sshift.ssh_terminal.os.write", fake_write)
            proc.write(b"hello-world-paste")
            assert proc._write_buffer == bytearray(b"o-world-paste")
            assert proc._writer_registered is True
            # Second write while buffered appends in order
            proc.write(b"-tail")
            assert proc._write_buffer == bytearray(b"o-world-paste-tail")
            # Flush via writable callback
            proc._on_writable()
            assert proc._write_buffer == bytearray()
            assert proc._writer_registered is False
            assert b"".join(writes) == b"hello-world-paste-tail"
            await proc.aclose()
        finally:
            try:
                os.close(r_fd)
            except OSError:
                pass
            try:
                os.close(w_fd)
            except OSError:
                pass

    asyncio.run(scenario())


@pytest.mark.parametrize("html_name", ["index.html", "web.html"])
def test_terminal_ui_paste_behavior(html_name: str):
    node = shutil.which("node")
    assert node
    result = subprocess.run(
        [
            node,
            str(ROOT / "tests/terminal_ui.cjs"),
            str(ROOT / "src/sshift/static" / html_name),
            str(ROOT / "src/sshift/static/terminal.js"),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
