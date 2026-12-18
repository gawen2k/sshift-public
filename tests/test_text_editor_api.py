"""Local and hosted editor POST boundaries using only scripted SFTP responses."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sftp_support import SessionFactory

from sshift.app import app as local_app
from sshift.app import get_browser
from sshift.sftp import SftpError
from sshift.ssh_browser import BrowserService
from sshift.ssh_diagnostics import CommandResult
from sshift.text_editor import TEXT_LIMIT
from sshift.web_app import create_app
from sshift.web_auth import COOKIE

REVISION = "a" * 64
NEW_REVISION = "b" * 64


@pytest.fixture(params=["local", "hosted"])
def editor_client(request, web):
    runner = AsyncMock(return_value=CommandResult(
        0, b'SSHIFT_LIST_V1\0{"version":1,"entries":[]}\0', b""))
    factory = SessionFactory(runner)
    mode = request.param
    if mode == "local":
        origin = "http://127.0.0.1:8765"
        application = local_app
        service = BrowserService(factory, permission_scope=lambda connection: "scope")
        application.dependency_overrides[get_browser] = lambda: service
    else:
        origin = "https://sshift.example.com"
        application = create_app(web.settings, sender=web.mail, clock=lambda: web.now[0])

        async def connect(site, connection):
            return await factory(connection)

        application.state.browser.connector.connect = connect
    try:
        with TestClient(application, base_url=origin) as client:
            if mode == "local":
                token = client.get("/api/ssh/token", headers={"X-SSHIFT-Request": "1"}).json()["token"]
                headers = {"Origin": origin, "X-SSHIFT-Token": token}
                key = client.post("/api/files/open", json={"target": "test-oci", "root": "/srv/project"},
                                  headers=headers).json()["context"]
                owner = None
            else:
                token, owner = web.signup("editor@example.com")
                client.cookies.set(COOKIE, token, domain="sshift.example.com", path="/")
                headers = {"Origin": origin, "X-SSHIFT-CSRF": owner.csrf}
                site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
                key = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()["context"]
                service = application.state.browser.bindings[key].service
            session = factory.sessions[0]
            session.read_text = AsyncMock(return_value=(b"KEY=value\r\n", REVISION))
            session.save_text = AsyncMock(return_value={"path": ".env", "size": 9, "revision": NEW_REVISION})
            scope = service._permission_scope(service._contexts[key])
            yield SimpleNamespace(client=client, app=application, mode=mode, service=service,
                                  session=session, context=key, headers=headers, scope=scope,
                                  origin=origin, owner=owner, web=web)
    finally:
        if mode == "local":
            application.dependency_overrides.clear()
            asyncio.run(service.aclose())


def read(editor, path=".env", **extra):
    return editor.client.post("/api/files/text/read", headers=editor.headers,
                              json={"context": editor.context, "path": path, **extra})


def save(editor, content=b"KEY=new\r\n", **changes):
    metadata = {"context": editor.context, "path": ".env", "revision": REVISION,
                "size": len(content), **changes}
    return editor.client.post("/api/files/text/save", content=content, headers={
        **editor.headers, "Content-Type": "application/octet-stream",
        "X-SSHIFT-Metadata": json.dumps(metadata),
    })


@pytest.mark.parametrize("path,content", [(".env", b"KEY=value\r\n"), ("notes.txt", b""),
                                         ("notes.md", b"\xef\xbb\xbf# title\n")])
def test_read_text_preserves_content_without_edit_permission(editor_client, path, content):
    editor = editor_client
    editor.session.read_text.return_value = content, REVISION
    response = read(editor, path)
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "context": editor.context, "path": path,
                               "content": content.decode(), "revision": REVISION, "size": len(content)}
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    editor.session.read_text.assert_awaited_once()


def test_save_requires_parent_permission_and_returns_new_revision(editor_client):
    editor = editor_client
    response = save(editor)
    assert response.status_code == 403 and response.json()["code"] == "management_blocked"
    editor.session.save_text.assert_not_awaited()
    editor.service.permissions.set(editor.scope, "", True)
    response = save(editor)
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "context": editor.context, "path": ".env",
                               "size": 9, "revision": NEW_REVISION}
    args, kwargs = editor.session.save_text.call_args
    assert args == ("/srv/project", ".env", b"KEY=new\r\n", REVISION)
    assert callable(kwargs["before_publish"]) and not editor.service._slot.locked()


@pytest.mark.parametrize("endpoint", ["read", "save"])
@pytest.mark.parametrize("unsafe", [{"Origin": "https://attacker.example"},
                                    {"X-SSHIFT-Token": "wrong", "X-SSHIFT-CSRF": "wrong"}])
def test_editor_endpoints_keep_auth_and_origin_before_sftp(editor_client, endpoint, unsafe):
    editor = editor_client
    response = editor.client.post(f"/api/files/text/{endpoint}", json={},
                                  headers={**editor.headers, **unsafe})
    assert response.status_code == 403
    editor.session.read_text.assert_not_awaited()
    editor.session.save_text.assert_not_awaited()
    assert editor.client.get(f"/api/files/text/{endpoint}").status_code == 405


@pytest.mark.parametrize("extra", [{"root": "/outside"}, {"cursor": "a" * 32},
                                   {"path": "../outside"}, {"path": ""}])
def test_read_rejects_path_overrides_and_extra_fields(editor_client, extra):
    response = read(editor_client, **extra)
    assert response.status_code == 400
    editor_client.session.read_text.assert_not_awaited()


@pytest.mark.parametrize("metadata", ['{"context":"a","context":"b"}',
                                      '{"context":"CURRENT_CONTEXT","path":".env","revision":"bad","size":0}'])
def test_save_rejects_duplicate_or_invalid_metadata(editor_client, metadata):
    editor = editor_client
    metadata = metadata.replace("CURRENT_CONTEXT", editor.context)
    response = editor.client.post("/api/files/text/save", content=b"", headers={
        **editor.headers, "Content-Type": "application/octet-stream", "X-SSHIFT-Metadata": metadata,
    })
    assert response.status_code == 400 and response.json()["code"] == "invalid_request"
    editor.session.save_text.assert_not_awaited()


@pytest.mark.parametrize("content,changes,status,code", [
    (b"secret\x00binary", {}, 422, "text_encoding"),
    (b"\xff", {}, 422, "text_encoding"),
    (b"text", {"size": 3}, 400, "invalid_request"),
    (b"text", {"size": 5}, 400, "invalid_request"),
    (b"", {"size": TEXT_LIMIT + 1}, 413, "text_limit"),
    (b"x" * (TEXT_LIMIT + 1), {"size": TEXT_LIMIT}, 413, "text_limit"),
], ids=["binary", "invalid-utf8", "body-longer", "body-shorter", "declared-limit", "actual-limit"])
def test_save_rejects_invalid_content_and_lengths_before_sftp(editor_client, content, changes, status, code):
    editor = editor_client
    editor.service.permissions.set(editor.scope, "", True)
    response = save(editor, content, **changes)
    assert response.status_code == status and response.json()["code"] == code
    assert "secret" not in response.text
    editor.session.save_text.assert_not_awaited()
    assert not editor.service._slot.locked()


@pytest.mark.parametrize("content,code", [(b"\xff", "text_encoding"),
                                         (b"x" * (TEXT_LIMIT + 1), "text_limit")],
                         ids=["invalid-utf8", "size-limit"])
def test_remote_non_text_and_oversized_read_are_rejected(editor_client, content, code):
    editor = editor_client
    editor.session.read_text.return_value = content, REVISION
    response = read(editor)
    assert response.json()["code"] == code
    assert response.status_code == (413 if code == "text_limit" else 422)
    assert not editor.service._slot.locked()


@pytest.mark.parametrize("result", [(b"text", "wrong"), ("text", REVISION),
                                    (b"text", True), (b"text",), {"content": "text"}])
def test_malformed_remote_read_result_is_not_reported_as_user_input_error(editor_client, result):
    editor = editor_client
    editor.session.read_text.return_value = result
    response = read(editor)
    assert response.status_code == 502 and response.json()["code"] == "invalid_response"
    assert editor.context not in editor.service._contexts and not editor.session.alive
    assert not editor.service._slot.locked()


@pytest.mark.parametrize("change", [{"size": 8}, {"size": True}, {"path": "other"},
                                    {"revision": "wrong"}, {"extra": "unexpected"}])
def test_malformed_remote_save_result_requires_reopening_context(editor_client, change):
    editor = editor_client
    editor.service.permissions.set(editor.scope, "", True)
    editor.session.save_text.return_value = {"path": ".env", "size": 9,
                                            "revision": NEW_REVISION, **change}
    response = save(editor)
    assert response.status_code == 502 and response.json()["code"] == "invalid_response"
    assert editor.context not in editor.service._contexts and not editor.session.alive
    assert not editor.service._slot.locked()


def test_save_reports_conflict_and_preserves_live_context(editor_client):
    editor = editor_client
    editor.service.permissions.set(editor.scope, "", True)
    editor.session.save_text.side_effect = SftpError("file_changed")
    response = save(editor)
    assert response.status_code == 409 and response.json()["code"] == "file_changed"
    assert editor.context in editor.service._contexts and editor.session.alive
    assert not editor.service._slot.locked()


def test_hosted_context_isolated_between_accounts_and_login_sessions(editor_client):
    editor = editor_client
    if editor.mode == "local":
        assert read(editor, context="z" * 32).status_code == 410
        return
    original = editor.client.cookies.get(COOKIE)
    token, other = editor.web.signup("other-editor@example.com")
    editor.client.cookies.set(COOKIE, token, domain="sshift.example.com", path="/")
    response = editor.client.post("/api/files/text/read", json={"context": editor.context, "path": ".env"},
                                  headers={"Origin": editor.origin, "X-SSHIFT-CSRF": other.csrf})
    assert response.status_code == 410
    editor.session.read_text.assert_not_awaited()
    editor.web.now[0] += 61
    asyncio.run(editor.web.auth.request("editor@example.com", "login", "same-owner-login"))
    token, same_owner = editor.web.auth.verify("editor@example.com", "login", editor.web.sent[-1][1])
    editor.client.cookies.set(COOKIE, token, domain="sshift.example.com", path="/")
    response = editor.client.post("/api/files/text/read", json={"context": editor.context, "path": ".env"},
                                  headers={"Origin": editor.origin, "X-SSHIFT-CSRF": same_owner.csrf})
    assert response.status_code == 410
    editor.client.cookies.set(COOKIE, original, domain="sshift.example.com", path="/")
    assert read(editor).status_code == 200


def test_expired_or_closed_context_rejects_read_and_save(editor_client):
    editor = editor_client
    editor.service.close(editor.context)
    assert read(editor).status_code == 410
    assert save(editor).status_code == 410
    editor.session.read_text.assert_not_awaited()
    editor.session.save_text.assert_not_awaited()
