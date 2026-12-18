"""Persistent browsing and credential/session teardown without SSH or OCI."""

import asyncio
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sftp_support import SessionFactory

from sshift.sftp import SftpError
from sshift.ssh_browser import (
    BrowseRequest,
    BrowserError,
    BrowserService,
    OperationRequest,
    sftp_command,
)
from sshift.ssh_diagnostics import CommandResult, ConnectionRequest
from sshift.web_app import create_app
from sshift.web_auth import COOKIE
from sshift.web_sites import HostedBrowser, SiteConnector


class Session:
    def __init__(self):
        self.alive = True
        self.calls = []
        self.failure = None

    async def list(self, root, path):
        self.calls.append(("list", root, path))
        if self.failure:
            self.alive = False
            raise SftpError(self.failure)
        return [{"name_hex": b"folder".hex(), "kind": "directory", "size": 0, "mtime_ns": 0}]

    async def storage(self, root):
        self.calls.append(("storage", root))
        return [{"path": "", "filesystem": "", "status": "ok", "total": 100,
                 "used": 50, "available": 40}], True

    def close(self):
        self.alive = False

    async def aclose(self):
        self.close()


class TransferSession(Session):
    async def open_download(self, root, path):
        self.calls.append(("download", root, path))
        session = self

        class Download:
            size = 8
            closed = False
            reads = 0

            async def read(self):
                if not session.alive:
                    raise SftpError("connection_lost")
                self.reads += 1
                return b"data" if self.reads <= 2 else b""

            async def aclose(self):
                self.closed = True

        self.download = Download()
        return self.download


def test_download_response_lease_holds_shared_slot_until_cleanup_and_touches_ttl():
    async def scenario():
        session = TransferSession()
        factory = AsyncMock(return_value=session)
        now = [0.0]
        browser = BrowserService(factory, clock=lambda: now[0])
        key = (await browser.open(ConnectionRequest("oci", "/srv/project")))["context"]
        lease = await browser.download(OperationRequest("download", key, "file.txt"))
        assert lease.size == 8
        with pytest.raises(BrowserError, match="다른 SSH"):
            await browser.list(BrowseRequest(key, ""))
        now[0] = 100.0
        assert await anext(lease) == b"data"
        assert browser._contexts[key].expires == 100.0 + 600
        assert b"".join([chunk async for chunk in lease]) == b"data"
        assert lease.complete and browser._slot.locked(), "slot spans response cleanup, not just the last read"
        await lease.aclose()
        await lease.aclose()
        assert not browser._slot.locked() and session.download.closed and session.alive
        await browser.list(BrowseRequest(key, ""))
        factory.assert_awaited_once()
        await browser.aclose()
    asyncio.run(scenario())


def test_download_response_abort_before_consumption_discards_context_and_releases_slot():
    async def scenario():
        session = TransferSession()
        browser = BrowserService(AsyncMock(return_value=session))
        key = (await browser.open(ConnectionRequest("oci", "/srv/project")))["context"]
        lease = await browser.download(OperationRequest("download", key, "file.txt"))
        await lease.aclose()
        assert not session.alive and session.download.closed and session.download.reads == 0
        assert key not in browser._contexts and not browser._slot.locked()
        await browser.aclose()
    asyncio.run(scenario())


def test_hosted_download_invalidation_blocks_next_chunk_and_releases_lease(web):
    _, user = web.signup("transfer-owner@example.com")
    site = web.sites.save(user, web.data)

    async def scenario():
        session = TransferSession()
        connector = AsyncMock()
        connector.connect.return_value = session
        browser = HostedBrowser(web.sites, connector)
        key = (await browser.open(user, site.id))["context"]
        lease = await browser.download(user, OperationRequest("download", key, "file.txt"))
        assert await anext(lease) == b"data"
        browser.invalidate(owner=user.id, session=user.session)
        with pytest.raises(BrowserError):
            await anext(lease)
        await lease.aclose()
        assert session.download.reads == 1 and not session.alive and session.download.closed
        assert not browser.bindings and not lease.service._slot.locked()
        connector.connect.assert_awaited_once()
    asyncio.run(scenario())


def test_folder_and_storage_requests_share_one_connection_and_close_it():
    async def scenario():
        session = Session()
        factory = AsyncMock(return_value=session)
        browser = BrowserService(factory)
        connection = ConnectionRequest("oci", "/srv/project")
        opened = await browser.open(connection)
        key = opened["context"]
        await browser.list(BrowseRequest(key, "folder"))
        await browser.storage(key)
        await browser.list(BrowseRequest(key, ""))
        factory.assert_awaited_once_with(connection)
        assert session.calls == [("list", "/srv/project", ""),
                                 ("list", "/srv/project", "folder"),
                                 ("storage", "/srv/project"),
                                 ("list", "/srv/project", "")]
        browser.close(key)
        assert not session.alive
        with pytest.raises(BrowserError, match="만료"):
            await browser.list(BrowseRequest(key, ""))
    asyncio.run(scenario())


def test_idle_timeout_closes_connection_without_another_http_request(monkeypatch):
    async def scenario():
        monkeypatch.setattr("sshift.ssh_browser.CONTEXT_TTL", 0.02)
        session = Session()
        browser = BrowserService(AsyncMock(return_value=session))
        key = (await browser.open(ConnectionRequest("oci", "/srv/project")))["context"]
        await asyncio.sleep(0.05)
        assert not session.alive and key not in browser._contexts
    asyncio.run(scenario())


def test_activity_extends_background_expiry_then_idle_closes_session(monkeypatch):
    monkeypatch.setattr("sshift.ssh_browser.CONTEXT_TTL", 0.12)

    async def scenario():
        session = Session()
        browser = BrowserService(AsyncMock(return_value=session))
        key = (await browser.open(ConnectionRequest("oci", "/srv/project")))["context"]
        await asyncio.sleep(0.08)
        browser.activity(key)
        await asyncio.sleep(0.08)
        assert session.alive and key in browser._contexts
        assert session.calls == [("list", "/srv/project", "")], "activity sends no SFTP"
        await asyncio.sleep(0.08)
        assert not session.alive and key not in browser._contexts
        with pytest.raises(BrowserError, match="만료"):
            browser.activity(key)
        await browser.aclose()

    asyncio.run(scenario())


def test_dead_or_corrupt_connection_is_discarded_and_needs_new_context():
    async def scenario():
        session = Session()
        browser = BrowserService(AsyncMock(return_value=session))
        key = (await browser.open(ConnectionRequest("oci", "/srv/project")))["context"]
        session.failure = "connection_lost"
        with pytest.raises(BrowserError) as error:
            await browser.list(BrowseRequest(key, "folder"))
        assert error.value.code == "connection_lost" and key not in browser._contexts
        with pytest.raises(BrowserError) as error:
            await browser.storage(key)
        assert error.value.code == "context_expired"
    asyncio.run(scenario())


def test_open_uses_subsystem_and_never_a_remote_python_or_shell_command():
    command = sftp_command(ConnectionRequest("oci", "/srv/quotes ' $(bad)"))
    assert command[-3:] == ["--", "oci", "sftp"]
    assert "-s" in command and "-n" not in command
    assert "StrictHostKeyChecking=yes" in command and "ForwardAgent=no" in command
    assert not any("python" in part or "/bin/sh" in part or "$(bad)" in part for part in command)


def test_sftp_command_is_accepted_by_openssh_with_conflicting_user_settings(tmp_path):
    config = tmp_path / "ssh_config"
    config.write_text("Host *\n    StdinNull yes\n    SessionType none\n")
    command = sftp_command(ConnectionRequest("example.invalid", "/data"))
    # -G evaluates temporary configuration and exits without contacting any host.
    result = subprocess.run(
        [command[0], "-G", "-F", str(config), *command[1:]],
        capture_output=True, text=True, timeout=5, check=True,
    )
    values = dict(line.split(" ", 1) for line in result.stdout.splitlines() if " " in line)
    assert values["stdinnull"] == "no"
    assert values["sessiontype"] == "subsystem"


def test_hosted_handshake_pins_ip_and_discards_sealed_keys_before_queries(web):
    _, owner = web.signup("owner@example.com")
    site = web.sites.save(owner, web.data)

    async def scenario():
        paths = []
        session = Session()

        async def connect(command):
            import fcntl

            path = command[command.index("-i") + 1]
            paths.append(path)
            assert Path(path).read_bytes() == web.sites.decrypt(site)
            assert command[-2:] == ["ubuntu@8.8.8.8", "sftp"]
            with open(path, "rb") as key:
                assert fcntl.fcntl(key.fileno(), fcntl.F_GET_SEALS) & fcntl.F_SEAL_WRITE
            return session

        connector = SiteConnector(web.sites, AsyncMock(return_value=["8.8.8.8"]),
                                  session_factory=connect)
        result = await connector.connect(site, ConnectionRequest(site.id, site.root))
        assert result is session and session.alive
        assert not os.path.exists(paths[0])
        await session.list(site.root, "")
        connector.resolver.assert_awaited_once()
    asyncio.run(scenario())


def test_same_account_other_login_session_cannot_reuse_context(web):
    _, user = web.signup("owner@example.com")
    site = web.sites.save(user, web.data)
    session = Session()
    connector = AsyncMock()
    connector.connect.return_value = session

    async def scenario():
        from dataclasses import replace

        browser = HostedBrowser(web.sites, connector)
        key = (await browser.open(user, site.id))["context"]
        with pytest.raises(BrowserError):
            await browser.list(replace(user, session="other-login"), BrowseRequest(key, ""))
        expires = browser.bindings[key].expires
        with pytest.raises(BrowserError):
            browser.activity(replace(user, session="other-login"), key)
        assert browser.bindings[key].expires == expires
        assert session.alive
        browser.invalidate(owner=user.id, session=user.session)
        assert not session.alive and not browser.bindings
    asyncio.run(scenario())


def test_logout_also_cancels_connection_still_authenticating(web):
    _, user = web.signup("owner@example.com")
    site = web.sites.save(user, web.data)

    async def scenario():
        started = asyncio.Event()
        closed = asyncio.Event()

        async def connecting(site, connection):
            started.set()
            try:
                await asyncio.Future()
            finally:
                closed.set()

        connector = AsyncMock()
        connector.connect = connecting
        browser = HostedBrowser(web.sites, connector)
        opening = asyncio.create_task(browser.open(user, site.id))
        await started.wait()
        browser.invalidate(owner=user.id, session=user.session)
        with pytest.raises(asyncio.CancelledError):
            await opening
        assert closed.is_set() and not browser.pending and not browser.bindings
    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["logout", "logout-all", "archive", "edit", "disable"])
def test_api_actions_close_real_session_objects_immediately(web, action):
    origin = web.settings.origin
    admin_token, admin = web.signup("admin@example.com")
    token, user = (web.signup("member@example.com") if action == "disable" else (admin_token, admin))
    app = create_app(web.settings, sender=web.mail, clock=lambda: web.now[0])
    runner = AsyncMock(return_value=CommandResult(
        0, b"SSHIFT_LIST_V1\0" + json.dumps({"version": 1, "entries": []}).encode() + b"\0", b""))
    factory = SessionFactory(runner)

    async def connect(site, connection):
        return await factory(connection)

    app.state.browser.connector.connect = connect
    headers = {"Origin": origin, "X-SSHIFT-CSRF": user.csrf}
    with TestClient(app, base_url=origin) as client:
        client.cookies.set(COOKIE, token)
        site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
        opened = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers)
        assert opened.status_code == 200
        channel = factory.sessions[0]
        assert channel.alive
        if action.startswith("logout"):
            response = client.post("/api/auth/logout", json={"all_sessions": action == "logout-all"}, headers=headers)
        elif action == "archive":
            response = client.post(f"/api/sites/{site['id']}/archive", json={}, headers=headers)
        elif action == "edit":
            response = client.post(f"/api/sites/{site['id']}", json={**web.data, "private_key": "", "name": "Changed"}, headers=headers)
        else:
            client.cookies.set(COOKIE, admin_token)
            response = client.post(f"/api/admin/users/{user.id}", json={"status": "disabled", "role": "member"}, headers={"Origin": origin, "X-SSHIFT-CSRF": admin.csrf})
        assert response.status_code == 200, response.text
        assert not channel.alive and not app.state.browser.bindings
        assert client.post("/api/files/activity", json={"context": opened.json()["context"]}, headers=headers).status_code in {401, 403, 410}


def test_hosted_lifespan_shutdown_closes_remaining_connections(web):
    token, user = web.signup("user@example.com")
    app = create_app(web.settings, sender=web.mail, clock=lambda: web.now[0])
    session = Session()
    app.state.browser.connector.connect = AsyncMock(return_value=session)
    headers = {"Origin": web.settings.origin, "X-SSHIFT-CSRF": user.csrf}
    with TestClient(app, base_url=web.settings.origin) as client:
        client.cookies.set(COOKIE, token)
        site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
        assert client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).status_code == 200
        assert session.alive
    assert not session.alive
