"""Check file APIs using mock SSH only, including origin/token/body boundaries."""

import json
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sftp_support import SessionFactory

from sshift.app import REQUEST_TOKEN, app, get_browser
from sshift.ssh_browser import BrowserService
from sshift.ssh_diagnostics import CommandResult

ORIGIN = "http://127.0.0.1:8765"
CONNECTION = {"target": "oci-dev", "root": "/srv/project"}


@pytest.fixture
def browser_client():
    data = {"version": 1, "entries": [{"name_hex": b"folder".hex(), "kind": "directory", "size": 0, "mtime_ns": 0}]}
    runner = AsyncMock(return_value=CommandResult(0, b"SSHIFT_LIST_V1\0" + json.dumps(data).encode() + b"\0", b""))
    service = BrowserService(SessionFactory(runner))
    app.dependency_overrides[get_browser] = lambda: service
    try:
        with TestClient(app, base_url=ORIGIN) as client:
            token = client.get("/api/ssh/token", headers={"X-SSHIFT-Request": "1"}).json()["token"]
            yield client, runner, {"Origin": ORIGIN, "X-SSHIFT-Token": token}
    finally:
        app.dependency_overrides.clear()


def test_browse_root_folder_parent_refresh_and_close(browser_client):
    client, runner, headers = browser_client
    assert client.get("/static/browser.js").status_code == 200
    assert 'id="file-browser"' in client.get("/").text
    runner.assert_not_awaited()
    opened = client.post("/api/files/open", json=CONNECTION, headers=headers)
    assert opened.status_code == 200 and opened.headers["cache-control"] == "no-store"
    root = opened.json()
    assert root["path"] == "" and root["parent"] is None and "target" not in root
    body = {"context": root["context"], "path": root["entries"][0]["path"]}
    child = client.post("/api/files/list", json=body, headers=headers).json()
    assert child["path"] == "folder" and child["parent"] == ""
    assert child["entries"][0]["path"] == "folder/folder"
    for path in [child["parent"], ""]:
        assert client.post("/api/files/list", json={**body, "path": path}, headers=headers).status_code == 200
    assert runner.await_count == 4
    assert client.post("/api/files/close", json={"context": root["context"]}, headers=headers).status_code == 200
    assert client.post("/api/files/list", json=body, headers=headers).status_code == 410
    assert runner.await_count == 4


@pytest.mark.parametrize("endpoint", ["open", "list", "close", "storage", "activity"])
@pytest.mark.parametrize("unsafe", [{"Origin": "https://attacker.example"}, {"Host": "127.0.0.1.evil.example"}, {"X-SSHIFT-Token": "wrong"}, {"Sec-Fetch-Site": "cross-site"}])
def test_all_file_endpoints_share_local_request_protection(browser_client, endpoint, unsafe):
    client, runner, headers = browser_client
    response = client.post(f"/api/files/{endpoint}", json=CONNECTION, headers={**headers, **unsafe})
    assert response.status_code == 403
    runner.assert_not_awaited()


def test_activity_renews_live_context_without_ssh_and_cannot_revive_expired(browser_client):
    client, runner, headers = browser_client
    key = client.post("/api/files/open", json=CONNECTION, headers=headers).json()["context"]
    service = app.dependency_overrides[get_browser]()
    context = service._contexts[key]
    original = context.expires
    now = [original - 1]
    service._clock = lambda: now[0]
    assert service._slot.acquire(blocking=False)
    try:
        response = client.post("/api/files/activity", json={"context": key}, headers=headers)
        assert response.status_code == 200 and context.expires == now[0] + 600
    finally:
        service._slot.release()
    now[0] = original + 1
    assert client.post("/api/files/activity", json={"context": key}, headers=headers).status_code == 200
    assert client.post("/api/files/activity", json={"context": key, "path": ""}, headers=headers).status_code == 400
    now[0] = context.expires
    assert client.post("/api/files/activity", json={"context": key}, headers=headers).status_code == 410
    assert key not in service._contexts and not context.session.alive
    runner.assert_awaited_once()


@pytest.mark.parametrize("endpoint", ["open", "list", "close", "storage"])
@pytest.mark.parametrize("body,status", [(b"secret" * 2000, 413), (b'{"path":"secret","path":"other"}', 400), (b"[" * 3000, 400)])
def test_file_endpoints_share_body_limits_and_duplicate_checks(browser_client, endpoint, body, status):
    client, runner, headers = browser_client
    response = client.post(f"/api/files/{endpoint}", content=body, headers={**headers, "Content-Type": "application/json"})
    assert response.status_code == status and "secret" not in response.text
    runner.assert_not_awaited()


def test_root_target_override_and_traversal_do_not_reach_ssh(browser_client):
    client, runner, headers = browser_client
    opened = client.post("/api/files/open", json=CONNECTION, headers=headers).json()
    for body, status in [
        ({"context": opened["context"], "path": "../secret"}, 400),
        ({"context": opened["context"], "path": "/secret"}, 400),
        ({"context": opened["context"], "path": "", "root": "/secret"}, 400),
        ({"context": opened["context"], "path": "", "target": "other"}, 400),
        ({"context": "x" * 32, "path": ""}, 410),
    ]:
        response = client.post("/api/files/list", json=body, headers=headers)
        assert response.status_code == status and "secret" not in response.text
    assert runner.await_count == 1


def test_raw_ssh_error_is_not_exposed(browser_client):
    client, runner, headers = browser_client
    runner.return_value = CommandResult(255, b"secret", b"secret host: Permission denied")
    response = client.post("/api/files/open", json=CONNECTION, headers=headers)
    assert response.status_code == 502 and response.json()["code"] == "authentication"
    assert "secret" not in response.text


def test_duplicate_token_is_rejected(browser_client):
    client, runner, headers = browser_client
    response = client.post("/api/files/open", json=CONNECTION, headers=[*headers.items(), ("X-SSHIFT-Token", "other")])
    assert response.status_code == 403
    runner.assert_not_awaited()


def test_storage_uses_existing_context_and_protects_root(browser_client):
    client, runner, headers = browser_client
    context = client.post("/api/files/open", json=CONNECTION, headers=headers).json()["context"]
    runner.return_value = CommandResult(0, b'SSHIFT_STORAGE_V1\0{"version":1,"partial":false,"storages":[{"path_hex":"","filesystem":"ext4","status":"ok","total":1000,"used":600,"available":350}]}\0', b"")
    response = client.post("/api/files/storage", json={"context": context}, headers=headers)
    assert response.status_code == 200 and response.json()["storages"][0]["available"] == 350
    assert response.json()["root"] == CONNECTION["root"]
    calls = runner.await_count
    assert client.post("/api/files/storage", json={"context": context, "root": "/other"}, headers=headers).status_code == 400
    assert runner.await_count == calls


@pytest.mark.parametrize("endpoint", ["download", "upload", "mkdir", "delete", "move", "rename", "permissions"])
@pytest.mark.parametrize("unsafe", [{"Origin": "https://attacker.example"}, {"X-SSHIFT-Token": "wrong"}])
def test_management_endpoints_keep_local_auth_before_any_ssh(browser_client, endpoint, unsafe):
    client, runner, headers = browser_client
    response = client.post(f"/api/files/{endpoint}", json={}, headers={**headers, **unsafe})
    assert response.status_code == 403 and response.json()["code"] == "forbidden"
    runner.assert_not_awaited()


@pytest.mark.parametrize("endpoint", ["delete", "move", "rename"])
def test_mutations_validate_body_then_block_ungranted_folders(browser_client, endpoint):
    client, runner, headers = browser_client
    opened = client.post("/api/files/open", json=CONNECTION, headers=headers).json()
    response = client.post(f"/api/files/{endpoint}", content=b"not json", headers=headers)
    assert response.status_code == 400
    fields = {
        "delete": {"recursive": False, "confirmed": True},
        "move": {"destination": "renamed"},
        "rename": {"name": "renamed"},
    }
    service = app.dependency_overrides[get_browser]()
    session = service._contexts[opened["context"]].session
    session.management_kind = AsyncMock(return_value="file")
    session.move, session.remove = AsyncMock(), AsyncMock()
    response = client.post(f"/api/files/{endpoint}", json={
        "context": opened["context"], "path": "file", **fields[endpoint],
    }, headers=headers)
    assert response.status_code == 403 and response.json()["code"] == "management_blocked"
    session.management_kind.assert_not_awaited()
    session.move.assert_not_awaited()
    session.remove.assert_not_awaited()
    runner.assert_awaited_once()


@pytest.mark.parametrize("limit", ["idle", "total", "cancel"])
@pytest.mark.parametrize("blocked_phase", ["start", "body"])
def test_complete_local_app_bounds_download_send_and_cleans_up(monkeypatch, limit, blocked_phase):
    import asyncio

    from sshift import management
    from sshift.ssh_browser import BrowserError
    from sshift.ssh_diagnostics import ConnectionRequest

    monkeypatch.setattr(management, "TRANSFER_IDLE_TIMEOUT", 0.02 if limit == "idle" else 1)
    monkeypatch.setattr(management, "TRANSFER_TIMEOUT", 0.02 if limit == "total" else 1)

    async def run():
        runner = AsyncMock(return_value=CommandResult(0, b'SSHIFT_LIST_V1\0{"version":1,"entries":[]}\0', b""))
        factory = SessionFactory(runner)
        service = BrowserService(factory)
        key = (await service.open(ConnectionRequest(**CONNECTION)))["context"]
        remote = AsyncMock()
        remote.size = 4
        remote.read.side_effect = [b"data", b""]
        factory.sessions[0].open_download = AsyncMock(return_value=remote)
        app.dependency_overrides[get_browser] = lambda: service
        payload = json.dumps({"context": key, "path": "file"}).encode()
        sent_request = False
        blocked = asyncio.Event()
        scope = {
            "type": "http", "asgi": {"spec_version": "2.4"}, "method": "POST",
            "scheme": "http", "server": ("127.0.0.1", 8765), "client": ("127.0.0.1", 1234),
            "http_version": "1.1", "path": "/api/files/download", "raw_path": b"/api/files/download",
            "query_string": b"", "headers": [
                (b"host", b"127.0.0.1:8765"), (b"origin", ORIGIN.encode()),
                (b"x-sshift-token", REQUEST_TOKEN.encode()), (b"content-type", b"application/json"),
            ],
        }

        async def receive():
            nonlocal sent_request
            if not sent_request:
                sent_request = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await asyncio.Future()

        async def send(message):
            if message["type"] == "http.response.start":
                assert message["status"] == 200
                headers = dict(message["headers"])
                assert headers[b"cache-control"] == b"no-store"
                assert headers[b"x-content-type-options"] == b"nosniff"
                assert b"frame-ancestors 'none'" in headers[b"content-security-policy"]
            if message["type"] == f"http.response.{blocked_phase}":
                blocked.set()
                await asyncio.Future()

        try:
            task = asyncio.create_task(app(scope, receive, send))
            await asyncio.wait_for(blocked.wait(), 0.5)
            if limit == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 0.5)
            else:
                with pytest.raises(BrowserError) as error:
                    await asyncio.wait_for(task, 0.5)
                assert error.value.code == "timeout"
            remote.aclose.assert_awaited_once()
            if blocked_phase == "start":
                remote.read.assert_not_awaited()
            assert not service._slot.locked() and key not in service._contexts
        finally:
            app.dependency_overrides.clear()
            await service.aclose()

    asyncio.run(run())


def test_local_headers_cover_static_json_and_errors(browser_client):
    client, _, headers = browser_client
    responses = [client.get("/static/browser.js"), client.get("/api/health"),
                 client.get("/absent"), client.post("/api/files/download", json={},
                 headers={**headers, "Origin": "https://attacker.example"})]
    assert [response.status_code for response in responses] == [200, 200, 404, 403]
    for response in responses:
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


def test_download_attachment_uses_token_post_and_preserves_headers(browser_client):
    client, runner, headers = browser_client
    context = client.post("/api/files/open", json=CONNECTION, headers=headers).json()["context"]
    from sshift.app import get_browser

    service = app.dependency_overrides[get_browser]()
    session = service._contexts[context].session
    remote = AsyncMock()
    remote.size = 4
    remote.read.side_effect = [b"data", b""]
    session.open_download = AsyncMock(return_value=remote)
    data = {"context": context, "path": "한글.txt"}
    response = client.post("/api/files/download", json=data, headers=headers)
    assert response.status_code == 200 and response.content == b"data"
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-length"] == "4"
    assert "filename*=UTF-8''%ED%95%9C%EA%B8%80.txt" in response.headers["content-disposition"]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    session.open_download.assert_awaited_once_with(CONNECTION["root"], "한글.txt")
    remote.aclose.assert_awaited_once()
    assert client.get("/api/files/download", params=data).status_code == 405
    assert not service._slot.locked()


def test_download_size_limit_and_request_override_are_rejected(browser_client):
    from sshift import management

    client, runner, headers = browser_client
    context = client.post("/api/files/open", json=CONNECTION, headers=headers).json()["context"]
    service = app.dependency_overrides[get_browser]()
    session = service._contexts[context].session
    remote = AsyncMock()
    remote.size = management.TRANSFER_LIMIT + 1
    session.open_download = AsyncMock(return_value=remote)
    response = client.post("/api/files/download", json={"context": context, "path": "file"}, headers=headers)
    assert response.status_code == 413 and response.json()["code"] == "transfer_limit"
    remote.read.assert_not_awaited()
    remote.aclose.assert_awaited_once()
    response = client.post("/api/files/download", json={"context": context, "path": "file", "root": "/secret"}, headers=headers)
    assert response.status_code == 400 and "secret" not in response.text
    assert session.open_download.await_count == 1 and not service._slot.locked()


def test_granted_http_mutations_and_bounded_binary_upload(browser_client, monkeypatch):
    from sshift import management

    monkeypatch.setattr(management, "TRANSFER_LIMIT", 4)
    client, runner, headers = browser_client
    context = client.post("/api/files/open", json=CONNECTION, headers=headers).json()["context"]
    service = app.dependency_overrides[get_browser]()
    session = service._contexts[context].session
    session.management_kind = AsyncMock(side_effect=lambda root, path:
                                        "directory" if path in {"", "folder"} else "file")
    session.mkdir, session.move, session.remove = AsyncMock(), AsyncMock(), AsyncMock()
    uploaded = []

    async def upload(root, path, chunks, *, before_publish):
        received = b"".join([chunk async for chunk in chunks])
        before_publish()
        uploaded.append(received)
        return {"path": path, "size": len(received)}

    session.upload = upload
    for path in ["", "folder"]:
        assert client.post("/api/files/permissions", json={
            "context": context, "path": path, "enabled": True, "confirmation": "편집 권한 추가",
        }, headers=headers).status_code == 200
    metadata = json.dumps({"context": context, "path": "", "name": "한글.txt", "size": 4})
    binary_headers = {**headers, "Content-Type": "application/octet-stream", "X-SSHIFT-Metadata": metadata}
    response = client.post("/api/files/upload", content=b"data", headers=binary_headers)
    assert response.status_code == 200 and response.json()["size"] == 4 and uploaded == [b"data"]
    response = client.post("/api/files/upload", content=b"extra", headers={**binary_headers, "Content-Length": "1"})
    assert response.status_code == 413 and uploaded == [b"data"]
    for op, data in [
        ("mkdir", {"path": "", "name": "folder"}),
        ("rename", {"path": "file", "name": "renamed"}),
        ("move", {"path": "renamed", "destination": "folder/renamed"}),
        ("delete", {"path": "folder", "recursive": True, "confirmed": True}),
    ]:
        assert client.post(f"/api/files/{op}", json={"context": context, **data}, headers=headers).status_code == 200
    assert session.mkdir.await_count == 1 and session.move.await_count == 2 and session.remove.await_count == 1
    assert not service._slot.locked()


def test_allowed_creation_and_upload_preserve_context_and_reject_existing_targets(browser_client):
    from sshift.sftp import SftpError

    client, _, headers = browser_client
    context = client.post("/api/files/open", json=CONNECTION, headers=headers).json()["context"]
    service = app.dependency_overrides[get_browser]()
    session = service._contexts[context].session
    targets = {}
    consumed = []

    async def mkdir(root, path):
        assert root == CONNECTION["root"]
        if path in targets:
            raise SftpError("target_exists")
        targets[path] = None

    async def upload(root, path, chunks, *, before_publish):
        assert root == CONNECTION["root"]
        if path in targets:
            raise SftpError("target_exists")
        data = b"".join([chunk async for chunk in chunks])
        consumed.append(data)
        before_publish()
        targets[path] = data
        return {"path": path, "size": len(data)}

    session.mkdir = AsyncMock(side_effect=mkdir)
    session.upload = AsyncMock(side_effect=upload)
    folder = {"context": context, "path": "", "name": "새 폴더"}
    response = client.post("/api/files/mkdir", json=folder, headers=headers)
    assert response.status_code == 200 and response.json()["path"] == "새 폴더"
    metadata = {"context": context, "path": "새 폴더", "name": "한글.txt", "size": 4}
    binary_headers = {**headers, "Content-Type": "application/octet-stream",
                      "X-SSHIFT-Metadata": json.dumps(metadata)}
    response = client.post("/api/files/upload", content=b"data", headers=binary_headers)
    assert response.status_code == 200 and response.json() == {"status": "ok", "path": "새 폴더/한글.txt", "size": 4}
    for response in [client.post("/api/files/mkdir", json=folder, headers=headers),
                     client.post("/api/files/upload", content=b"evil", headers=binary_headers)]:
        assert response.status_code == 409 and response.json()["code"] == "target_exists"
        assert response.json()["message"] == "같은 이름의 대상이 있습니다. 다른 이름을 사용하세요."
    assert consumed == [b"data"] and targets["새 폴더/한글.txt"] == b"data"
    assert context in service._contexts and not service._slot.locked()
    for operation, data in [("mkdir", {**folder, "root": "/other"}),
                            ("mkdir", {**folder, "name": "../escape"})]:
        assert client.post(f"/api/files/{operation}", json=data, headers=headers).status_code == 400
    response = client.post("/api/files/upload", content=b"data", headers={
        **binary_headers, "X-SSHIFT-Metadata": json.dumps({**metadata, "target": "other"}),
    })
    assert response.status_code == 400
    assert session.mkdir.await_count == 2 and session.upload.await_count == 2


@pytest.mark.parametrize("operation", ["mkdir", "upload"])
@pytest.mark.parametrize("closed", [False, True])
def test_creation_failure_reports_closed_context_before_further_listing(browser_client, operation, closed):
    from sshift.sftp import SftpError

    client, runner, headers = browser_client
    context = client.post("/api/files/open", json=CONNECTION, headers=headers).json()["context"]
    service = app.dependency_overrides[get_browser]()
    session = service._contexts[context].session

    async def failed(root, path, *args, **kwargs):
        if closed:
            session.close()
        raise SftpError("operation_failed")

    setattr(session, operation, failed)
    data = {"context": context, "path": "", "name": "new"}
    if operation == "upload":
        response = client.post("/api/files/upload", content=b"data", headers={
            **headers, "Content-Type": "application/octet-stream",
            "X-SSHIFT-Metadata": json.dumps({**data, "size": 4}),
        })
    else:
        response = client.post("/api/files/mkdir", json=data, headers=headers)
    assert response.status_code == (410 if closed else 422)
    assert response.json()["code"] == ("connection_lost" if closed else "operation_failed")
    listing = client.post("/api/files/list", json={"context": context, "path": ""}, headers=headers)
    assert listing.status_code == (410 if closed else 200)
    assert runner.await_count == (1 if closed else 2)
    assert not service._slot.locked()
