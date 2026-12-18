"""Folder ZIP downloads use bounded memory and mocked SSH/SFTP only."""

import asyncio
import io
import stat
import zipfile
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect
from test_sftp import ManagementServer, attrs, connect

from sshift import folder_archive, management, sftp
from sshift.app import REQUEST_TOKEN, app, get_browser
from sshift.download_response import DownloadResponse
from sshift.sftp import DirectoryPage
from sshift.ssh_browser import BrowseRequest, BrowserError, BrowserService, OperationRequest
from sshift.ssh_diagnostics import ConnectionRequest, DiagnosticError
from sshift.web_app import create_app
from sshift.web_auth import COOKIE, WebError
from sshift.web_sites import HostedBrowser


def entry(name, kind="file", size=0):
    raw = name.encode() if isinstance(name, str) else name
    return {"name_hex": raw.hex(), "kind": kind, "size": size, "mtime_ns": 0}


class Session:
    def __init__(self):
        self.alive = True
        self.pages = {"": [entry("folder", "directory")],
                      "folder": [entry("hello.txt", size=5), entry("empty", "directory"),
                                 entry("sub", "directory")],
                      "folder/empty": [], "folder/sub": [entry("한글.txt", size=3)]}
        self.files = {"folder/hello.txt": b"hello", "folder/sub/한글.txt": b"abc"}
        self.page_size = 1
        self.active_listing = None
        self.released = []
        self.downloads = []
        self.on_page = self.on_chunk = None

    async def read_page(self, root, path, resume):
        assert root == "/srv/project"
        if self.on_page:
            self.on_page(path)
        if resume is None:
            assert self.active_listing is None
            resume = SimpleNamespace(handle=b"directory", position=0)
            self.active_listing = resume
        else:
            assert resume is self.active_listing
        rows = self.pages[path][resume.position:resume.position + self.page_size]
        resume.position += len(rows)
        if resume.position == len(self.pages[path]):
            resume.handle = b""
            self.active_listing = None
            return DirectoryPage(rows, None)
        return DirectoryPage(rows, resume)

    async def release_listing(self, resume):
        self.released.append(resume)
        resume.handle = b""
        self.active_listing = None

    async def open_download(self, root, path):
        assert root == "/srv/project" and self.active_listing is None
        session = self
        data = self.files[path]

        class Remote:
            size = len(data)
            position = 0
            closed = False

            async def read(self):
                if session.on_chunk:
                    await session.on_chunk(path)
                chunk = data[self.position:self.position + 2]
                self.position += len(chunk)
                return chunk

            async def aclose(self):
                self.closed = True

        remote = Remote()
        self.downloads.append((path, remote))
        return remote

    def close(self):
        self.alive = False
        if self.active_listing:
            self.active_listing.handle = b""
        self.active_listing = None

    async def aclose(self):
        self.close()


async def opened(session, **options):
    service = BrowserService(AsyncMock(return_value=session), **options)
    listing = await service.open(ConnectionRequest("oci", "/srv/project"))
    return service, listing["context"]


async def contents(lease):
    try:
        return b"".join([chunk async for chunk in lease])
    finally:
        await lease.aclose()


@pytest.mark.parametrize("path,prefix", [("folder", "folder/"), ("", "folder/")])
def test_archive_preserves_files_hierarchy_empty_folders_and_response_lease(path, prefix):
    async def scenario():
        session = Session()
        service, key = await opened(session)
        lease = await service.download_folder(OperationRequest("download-folder", key, path))
        assert service._slot.locked() and session.active_listing is None
        assert all(remote.closed for _, remote in session.downloads)
        with pytest.raises(BrowserError) as error:
            await service.list(BrowseRequest(key, ""))
        assert error.value.code == "busy"
        data = b"".join([chunk async for chunk in lease])
        assert len(data) == lease.size and lease.complete and service._slot.locked()
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            assert archive.namelist() == [prefix, prefix + "hello.txt", prefix + "empty/",
                                          prefix + "sub/", prefix + "sub/한글.txt"]
            assert archive.read(prefix + "hello.txt") == b"hello"
            assert archive.read(prefix + "sub/한글.txt") == b"abc"
            assert archive.getinfo(prefix + "empty/").is_dir()
        await lease.aclose()
        await lease.aclose()
        assert lease.remote.buffer.closed and not service._slot.locked() and session.alive
        await service.aclose()
    asyncio.run(scenario())


def test_existing_pagination_handle_is_released_before_archive_listing():
    async def scenario():
        session = Session()
        session.pages[""].append(entry("other", "directory"))
        service, key = await opened(session)
        held = service._contexts[key].listing_resume.page
        assert session.active_listing is held
        lease = await service.download_folder(OperationRequest("download-folder", key, "folder"))
        assert session.released == [held] and held.handle == b""
        await contents(lease)
        await service.aclose()
    asyncio.run(scenario())


def test_empty_registered_root_produces_valid_empty_zip():
    async def scenario():
        session = Session()
        session.pages[""] = []
        service, key = await opened(session)
        lease = await service.download_folder(OperationRequest("download-folder", key, ""))
        with zipfile.ZipFile(io.BytesIO(await contents(lease))) as archive:
            assert archive.namelist() == []
        assert session.alive and not service._slot.locked()
        await service.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("name,kind", [("link", "symlink"), ("fifo", "special"),
                                      ("a\\b", "file"), ("C:secret", "file"),
                                      (b"\xff", "file"), ("bad\nname", "file")])
def test_unsafe_archive_entries_fail_without_silently_skipping_or_downloading(name, kind):
    async def scenario():
        session = Session()
        session.pages["folder"] = [entry("safe", size=1), entry(name, kind)]
        session.files["folder/safe"] = b"a"
        service, key = await opened(session)
        with pytest.raises(BrowserError) as error:
            await service.download_folder(OperationRequest("download-folder", key, "folder"))
        assert error.value.code == "archive_entry"
        assert not session.downloads and session.active_listing is None
        assert not service._slot.locked() and session.alive
        await service.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("limit", ["entries", "depth", "original-bytes", "zip-bytes"])
def test_archive_limits_stop_preparation_and_clean_all_handles(monkeypatch, limit):
    async def scenario():
        session = Session()
        if limit == "entries":
            monkeypatch.setattr(folder_archive, "ENTRY_LIMIT", 2)
        elif limit == "depth":
            monkeypatch.setattr(folder_archive, "DEPTH_LIMIT", 1)
        elif limit == "original-bytes":
            monkeypatch.setattr(management, "TRANSFER_LIMIT", 4096)
            session.pages["folder"] = [entry("a", size=3000), entry("b", size=3000)]
            session.files = {"folder/a": b"a" * 3000, "folder/b": b"b" * 3000}
        else:
            monkeypatch.setattr(management, "TRANSFER_LIMIT", 100)
        service, key = await opened(session)
        with pytest.raises(BrowserError) as error:
            await service.download_folder(OperationRequest("download-folder", key, "folder"))
        assert error.value.code == ("archive_limit" if limit in {"entries", "depth"}
                                   else "transfer_limit")
        assert session.active_listing is None and not service._slot.locked()
        assert all(remote.closed for _, remote in session.downloads)
        if limit == "original-bytes":
            assert [path for path, _ in session.downloads] == ["folder/a"]
        await service.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("reason", ["cancel", "timeout"])
def test_archive_preparation_cancel_or_timeout_discards_context_and_frees_slot(monkeypatch, reason):
    async def scenario():
        session = Session()
        started = asyncio.Event()

        async def blocked(path):
            started.set()
            await asyncio.Future()

        session.on_chunk = blocked
        if reason == "timeout":
            monkeypatch.setattr(management, "TRANSFER_TIMEOUT", 0.02)
        service, key = await opened(session)
        task = asyncio.create_task(service.download_folder(
            OperationRequest("download-folder", key, "folder")))
        await started.wait()
        if reason == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(BrowserError) as error:
                await task
            assert error.value.code == "timeout"
        assert key not in service._contexts and not session.alive
        assert all(remote.closed for _, remote in session.downloads)
        assert not service._slot.locked()
        await service.aclose()
    asyncio.run(scenario())


def test_prepared_archive_abort_before_response_read_discards_buffer_and_context():
    async def scenario():
        session = Session()
        service, key = await opened(session)
        lease = await service.download_folder(OperationRequest("download-folder", key, "folder"))
        await lease.aclose()
        assert lease.remote.buffer.closed and key not in service._contexts
        assert not session.alive and not service._slot.locked()
    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["start", "body"])
def test_folder_response_send_failure_closes_buffer_context_and_slot(phase):
    async def scenario():
        session = Session()
        service, key = await opened(session)
        lease = await service.download_folder(OperationRequest("download-folder", key, "folder"))

        async def receive():
            await asyncio.Future()

        async def send(message):
            if message["type"] == f"http.response.{phase}":
                raise OSError("client disconnected")

        with pytest.raises(ClientDisconnect):
            await DownloadResponse(lease, "folder.zip")(
                {"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
        assert lease.remote.buffer.closed and not service._slot.locked()
        assert not session.alive and key not in service._contexts
    asyncio.run(scenario())


def test_expired_context_during_archive_preparation_cannot_be_revived():
    async def scenario():
        session = Session()
        now = [0.0]
        service, key = await opened(session, clock=lambda: now[0])

        async def expired(path):
            now[0] = service._contexts[key].expires + 1

        session.on_chunk = expired
        with pytest.raises(BrowserError) as error:
            await service.download_folder(OperationRequest("download-folder", key, "folder"))
        assert error.value.code == "context_expired"
        assert not session.alive and key not in service._contexts and not service._slot.locked()
    asyncio.run(scenario())


@pytest.mark.parametrize("reason", ["logout", "site-edit"])
@pytest.mark.parametrize("phase", ["page", "chunk", "response"])
def test_hosted_auth_is_checked_during_every_archive_phase(web, reason, phase):
    _, user = web.signup("archive-owner@example.com")
    site = web.sites.save(user, web.data)

    async def scenario():
        session = Session()
        connector = SimpleNamespace(connect=AsyncMock(return_value=session))
        browser = HostedBrowser(web.sites, connector)
        key = (await browser.open(user, site.id))["context"]

        def revoke():
            if reason == "logout":
                web.auth.logout(user)
            else:
                web.sites.save(user, {**web.data, "name": "Changed", "private_key": ""}, site.id)

        async def chunk(path):
            revoke()

        if phase == "page":
            session.on_page = lambda path: revoke()
        elif phase == "chunk":
            session.on_chunk = chunk
        request = OperationRequest("download-folder", key, "folder")
        if phase == "response":
            lease = await browser.download_folder(user, request)
            revoke()
            with pytest.raises((WebError, BrowserError)):
                await anext(lease)
            await lease.aclose()
            assert lease.remote.buffer.closed
        else:
            with pytest.raises((WebError, BrowserError)):
                await browser.download_folder(user, request)
        assert not browser.bindings and not browser.slot.locked() and not session.alive
        assert all(remote.closed for _, remote in session.downloads)
    asyncio.run(scenario())


@pytest.mark.parametrize("other", ["session", "account"])
def test_hosted_other_login_session_or_account_cannot_download_owner_folder(web, other):
    _, user = web.signup("archive-owner@example.com")
    site = web.sites.save(user, web.data)

    async def scenario():
        session = Session()
        browser = HostedBrowser(web.sites, SimpleNamespace(connect=AsyncMock(return_value=session)))
        key = (await browser.open(user, site.id))["context"]
        with pytest.raises(BrowserError):
            await browser.download_folder(replace(user, **{other if other == "session" else "id": "another-owner"}),
                                          OperationRequest("download-folder", key, "folder"))
        assert not session.downloads and session.alive and not browser.slot.locked()
        await browser.aclose()
    asyncio.run(scenario())


def test_real_sftp_zip_closes_listing_handles_and_keeps_lstat_realpath_file_checks(monkeypatch):
    async def scenario():
        server = ManagementServer()
        server.listings[b"/data"] = [(b"folder", attrs())]
        server.add_directory(b"/data/folder/empty")
        server.add_file(b"/data/folder/first", b"first")
        server.add_file(b"/data/folder/second", b"second")
        monkeypatch.setattr(sftp, "ENTRY_LIMIT", 2)
        server.batches[b"/data/folder"] = [server.listings[b"/data/folder"][:2],
                                          server.listings[b"/data/folder"][2:]]
        session, process, calls = await connect(monkeypatch, server)
        service = BrowserService(AsyncMock(return_value=session))
        key = (await service.open(ConnectionRequest("oci", "/data")))["context"]
        lease = await service.download_folder(OperationRequest("download-folder", key, "folder"))
        data = await contents(lease)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            assert archive.read("folder/first") == b"first"
            assert archive.read("folder/second") == b"second"
            assert archive.getinfo("folder/empty/").is_dir()
        assert not server.handles and not session._busy and session.alive
        assert len(calls) == 1 and all(flags == 1 for _, flags, _ in server.opened)
        assert {7, 16, 8, 12, 4, 5}.issubset({request[0] for request in server.requests})
        await service.aclose()
        assert process.reaped == 1
    asyncio.run(scenario())


def test_folder_zip_rejects_realpath_escape_before_file_open(monkeypatch):
    async def scenario():
        server = ManagementServer()
        server.listings[b"/data"] = [(b"folder", attrs())]
        session, _, _ = await connect(monkeypatch, server)
        service = BrowserService(AsyncMock(return_value=session))
        key = (await service.open(ConnectionRequest("oci", "/data")))["context"]
        server.realpaths[b"/data/folder"] = b"/outside"
        with pytest.raises(DiagnosticError) as error:
            await service.download_folder(OperationRequest("download-folder", key, "folder"))
        assert error.value.code == "root_symlink" and not server.opened
        assert not server.handles and not service._slot.locked()
        await service.aclose()
    asyncio.run(scenario())


def test_file_change_during_zip_preparation_is_rejected_before_response(monkeypatch):
    async def scenario():
        server = ManagementServer()
        server.listings[b"/data"] = [(b"folder", attrs())]
        server.add_file(b"/data/folder/changing", b"original")
        session, _, _ = await connect(monkeypatch, server)
        service = BrowserService(AsyncMock(return_value=session))
        key = (await service.open(ConnectionRequest("oci", "/data")))["context"]

        def changed(kind, response):
            if kind == 5:
                server.directories[b"/data/folder/changing"] = attrs(stat.S_IFREG | 0o644, 8, 999)
            return response

        server.tamper = changed
        with pytest.raises(BrowserError) as error:
            await service.download_folder(OperationRequest("download-folder", key, "folder"))
        assert error.value.code == "file_changed"
        assert not server.handles and not session._busy and not service._slot.locked()
        await service.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["local", "hosted"])
def test_folder_download_api_auth_strict_body_root_attachment_and_get_rejection(web, mode):
    session = Session()
    origin = "http://127.0.0.1:8765" if mode == "local" else web.settings.origin
    if mode == "local":
        service = BrowserService(AsyncMock(return_value=session))
        application = app
        app.dependency_overrides[get_browser] = lambda: service
        headers = {"Origin": origin, "X-SSHIFT-Token": REQUEST_TOKEN}
        open_path, open_data = "/api/files/open", {"target": "oci", "root": "/srv/project"}
        token = None
    else:
        token, user = web.signup("api-archive@example.com")
        application = create_app(web.settings, sender=web.mail, clock=lambda: web.now[0])
        application.state.browser.connector.connect = AsyncMock(return_value=session)
        headers = {"Origin": origin, "X-SSHIFT-CSRF": user.csrf}
        site = web.sites.save(user, web.data)
        open_path, open_data = f"/api/sites/{site.id}/open", {}
    try:
        with TestClient(application, base_url=origin) as client:
            if token:
                client.cookies.set(COOKIE, token)
            key = client.post(open_path, json=open_data, headers=headers).json()["context"]
            body = {"context": key, "path": ""}
            endpoint = "/api/files/download-folder"
            assert client.post(endpoint, json=body, headers={**headers, "Origin": "https://evil.example"}).status_code == 403
            credential = "X-SSHIFT-Token" if mode == "local" else "X-SSHIFT-CSRF"
            assert client.post(endpoint, json=body, headers={**headers, credential: "wrong"}).status_code == 403
            assert client.post(endpoint, json={**body, "root": "/other"}, headers=headers).status_code == 400
            assert client.post(endpoint, content='{"context":"' + key + '","path":"","path":"folder"}',
                               headers={**headers, "Content-Type": "application/json"}).status_code == 400
            assert not session.downloads
            response = client.post(endpoint, json=body, headers=headers)
            assert response.status_code == 200
            assert response.headers["content-type"] == "application/octet-stream"
            assert response.headers["content-length"] == str(len(response.content))
            assert "folder.zip" in response.headers["content-disposition"]
            assert response.headers["cache-control"] == "no-store"
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                assert archive.read("folder/hello.txt") == b"hello"
            assert client.get(endpoint, params=body).status_code == 405
    finally:
        if mode == "local":
            app.dependency_overrides.clear()


def test_folder_request_root_is_allowed_without_changing_regular_file_contract():
    key = "a" * 32
    assert OperationRequest.parse("download-folder", {"context": key, "path": ""}).path == ""
    with pytest.raises(BrowserError):
        OperationRequest.parse("download", {"context": key, "path": ""})
