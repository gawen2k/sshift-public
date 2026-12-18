"""Folder grants stay explicit, tenant scoped, and required at mutation boundaries."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sftp_support import SessionFactory

from sshift import management
from sshift.app import app, get_browser
from sshift.folder_permissions import HostedPermissions, LocalPermissions, MemoryPermissions
from sshift.local_vault import LocalVault
from sshift.sftp import SftpError
from sshift.ssh_browser import (
    BrowseRequest,
    BrowserError,
    BrowserService,
    OperationRequest,
    PermissionRequest,
)
from sshift.ssh_diagnostics import CommandResult, ConnectionRequest, DiagnosticError
from sshift.web_app import COOKIE, create_app
from sshift.web_sites import Site
from sshift.web_store import WebStore

CONNECTION = {"target": "oci-dev", "root": "/srv/project"}
ORIGIN = "http://127.0.0.1:8765"
HOSTED_ORIGIN = "https://sshift.example.com"
CONFIRMATION = "편집 권한 추가"
DIRECTORIES = {"", "folder", "folder/child", "destination"}


def listing_payload():
    entries = [
        {"name_hex": name.hex(), "kind": kind, "size": 0, "mtime_ns": 0}
        for name, kind in [(b"folder", "directory"), (b"file.txt", "file"), (b"link", "symlink")]
    ]
    return b"SSHIFT_LIST_V1\0" + json.dumps({"version": 1, "entries": entries}).encode() + b"\0"


def permission_request(context, path, enabled=True):
    return PermissionRequest.parse({
        "context": context, "path": path, "enabled": enabled,
        "confirmation": CONFIRMATION if enabled else "",
    })


def prepare_session(session):
    session.management_kind = AsyncMock(side_effect=lambda root, path:
                                        "directory" if path in DIRECTORIES else "file")
    session.move, session.remove = AsyncMock(), AsyncMock()


async def opened_service(**kwargs):
    runner = AsyncMock(return_value=CommandResult(0, listing_payload(), b""))
    factory = SessionFactory(runner)
    service = BrowserService(factory, **kwargs)
    opened = await service.open(ConnectionRequest.parse(CONNECTION))
    prepare_session(factory.sessions[-1])
    return service, opened, factory


@pytest.mark.parametrize("kind", ["memory", "local", "hosted"])
def test_provider_scopes_revoke_and_relocate_are_exact(tmp_path, kind):
    if kind == "memory":
        provider = MemoryPermissions()
    elif kind == "local":
        provider = LocalPermissions(tmp_path / "local")
    else:
        provider = HostedPermissions(WebStore(tmp_path / "hosted"))
    for path in ["", "folder", "folder/child", "folderish"]:
        provider.set("site-a", path, True)
    provider.set("site-b", "folder", True)
    provider.set("site-a", "folder", False)
    assert provider.get("site-a") == {"", "folder/child", "folderish"}
    assert provider.get("site-b") == {"folder"}
    provider.set("site-a", "folder", True)
    provider.relocate("site-a", "folder", "renamed")
    assert provider.get("site-a") == {"", "renamed", "renamed/child", "folderish"}
    assert provider.get("site-b") == {"folder"}
    provider.relocate("site-a", "renamed", None)
    assert provider.get("site-a") == {"", "folderish"}


@pytest.mark.parametrize("kind", ["local", "hosted"])
def test_persistent_provider_restores_grants_and_revocation_after_restart(tmp_path, kind):
    directory = tmp_path / "permissions"

    def reopen():
        return LocalPermissions(directory) if kind == "local" else HostedPermissions(WebStore(directory))

    provider = reopen()
    provider.set("site-a", "folder", True)
    provider.set("site-a", "folder/child", True)
    restored = reopen()
    assert restored.get("site-a") == {"folder", "folder/child"}
    assert restored.get("site-b") == set()
    restored.set("site-a", "folder", False)
    assert reopen().get("site-a") == {"folder/child"}


def test_local_permission_read_is_lazy_and_written_state_is_private(tmp_path):
    directory = tmp_path / "permissions"
    provider = LocalPermissions(directory)
    assert provider.get("site") == set() and not directory.exists()
    provider.set("site", "folder", True)
    assert directory.stat().st_mode & 0o777 == 0o700
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in directory.iterdir())


def vault_site():
    return Site("vault-" + "a" * 32, "local", "server", "oci.example.com", 22,
                "ubuntu", "/srv/project", "ssh-ed25519 test-host-key", b"test-credential", 1)


def test_local_vault_scope_survives_new_unlock_id_name_and_credential():
    provider = MemoryPermissions()
    vault = LocalVault(BrowserService(), clock=lambda: 100.0)
    original = vault_site()
    reopened = replace(original, id="vault-" + "b" * 32, name="renamed",
                       credential=b"rotated-test-credential", revision=2)
    vault.sites = {site.id: site for site in [original, reopened]}
    first = vault.permission_scope(ConnectionRequest(original.id, original.root))
    second = vault.permission_scope(ConnectionRequest(reopened.id, reopened.root))
    provider.set(first, "folder", True)
    assert first == second and provider.get(second) == {"folder"}
    direct = vault.permission_scope(ConnectionRequest("ubuntu@oci.example.com", original.root))
    assert direct != first and provider.get(direct) == set()


@pytest.mark.parametrize("change", [
    {"host": "other.example.com"}, {"port": 2222}, {"username": "other"},
    {"root": "/srv/other"}, {"host_key": "ssh-ed25519 other-test-host-key"},
])
def test_local_vault_scope_does_not_reuse_grants_for_changed_connection(change):
    provider = MemoryPermissions()
    vault = LocalVault(BrowserService(), clock=lambda: 100.0)
    original = vault_site()
    changed = replace(original, id="vault-" + "b" * 32, **change)
    vault.sites = {site.id: site for site in [original, changed]}
    first = vault.permission_scope(ConnectionRequest(original.id, original.root))
    second = vault.permission_scope(ConnectionRequest(changed.id, changed.root))
    provider.set(first, "folder", True)
    assert first != second and provider.get(second) == set()


@pytest.mark.parametrize("change", [
    {"confirmation": ""}, {"confirmation": " 편집 권한 추가"},
    {"confirmation": "편집 권한 추가 "}, {"confirmation": "편집권한추가"},
    {"confirmation": "편집 권한 추가\n"}, {"confirmation": True},
    {"enabled": 1}, {"enabled": "true"}, {"path": "../outside"},
    {"root": "/other"},
])
def test_permission_enable_requires_exact_confirmation_and_safe_shape(change):
    data = {"context": "a" * 32, "path": "folder", "enabled": True, "confirmation": CONFIRMATION}
    with pytest.raises((BrowserError, management.ManagementError, ValueError)):
        PermissionRequest.parse({**data, **change})


def test_listing_shows_explicit_grants_and_service_reconnect_preserves_them():
    async def run():
        service, opened, factory = await opened_service()
        key = opened["context"]
        try:
            assert opened["editable"] is False and opened["editable_paths"] == []
            assert all(entry["editable"] is False for entry in opened["entries"])
            await service.set_permissions(permission_request(key, ""))
            root = await service.list(BrowseRequest(key, ""))
            by_name = {entry["name"]: entry for entry in root["entries"]}
            assert root["editable"] is True and root["editable_paths"] == [""]
            assert by_name["file.txt"]["editable"] is True
            assert by_name["folder"]["editable"] is False
            assert by_name["link"]["editable"] is False
            child = await service.list(BrowseRequest(key, "folder"))
            assert child["editable"] is False
            assert all(entry["editable"] is False for entry in child["entries"])
            await service.set_permissions(permission_request(key, "folder"))
            await service.set_permissions(permission_request(key, "", False))
            root = await service.list(BrowseRequest(key, ""))
            assert root["editable"] is False and root["editable_paths"] == ["folder"]
            assert next(entry for entry in root["entries"] if entry["name"] == "folder")["editable"] is True
            service.close(key)
            restored = await service.open(ConnectionRequest.parse(CONNECTION))
            prepare_session(factory.sessions[-1])
            assert restored["context"] != key and restored["editable_paths"] == ["folder"]
            other_root = await service.open(ConnectionRequest.parse({**CONNECTION, "root": "/srv/other"}))
            assert other_root["editable_paths"] == []
            other_target = await service.open(ConnectionRequest.parse({**CONNECTION, "target": "other"}))
            assert other_target["editable_paths"] == []
        finally:
            await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["file", "root_unavailable", "root_symlink"])
def test_setting_grant_rejects_missing_non_directory_and_link_targets(failure):
    async def run():
        provider = MemoryPermissions()
        service, opened, factory = await opened_service(
            permissions=provider, permission_scope=lambda connection: "site",
        )
        session = factory.sessions[-1]
        session.management_kind = AsyncMock(return_value="file")
        if failure != "file":
            session.management_kind.side_effect = SftpError(failure)
        try:
            with pytest.raises((BrowserError, DiagnosticError)):
                await service.set_permissions(permission_request(opened["context"], "folder"))
            assert provider.get("site") == set()
        finally:
            await service.aclose()

    asyncio.run(run())


def test_setting_grant_rechecks_authorization_after_remote_validation():
    async def run():
        provider = MemoryPermissions()
        service, opened, factory = await opened_service(
            permissions=provider, permission_scope=lambda connection: "site",
        )
        revoked = [False]

        async def classify(root, path):
            revoked[0] = True
            return "directory"

        def verify():
            if revoked[0]:
                raise BrowserError("context_expired")

        factory.sessions[-1].management_kind = classify
        try:
            with pytest.raises(BrowserError) as error:
                await service.set_permissions(permission_request(opened["context"], "folder"), verify)
            assert error.value.code == "context_expired" and provider.get("site") == set()
        finally:
            await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("path,grants,allowed", [
    ("file.txt", [""], True),
    ("folder/file.txt", ["folder"], True),
    ("folder/file.txt", [""], False),
    ("folder", [""], False),
    ("folder", ["folder"], True),
    ("folder/child", ["folder"], False),
    ("folder/file.txt", ["folder/file.txt"], False),
])
def test_file_delete_needs_parent_grant_and_directory_delete_needs_own_grant(path, grants, allowed):
    async def run():
        provider = MemoryPermissions()
        service, opened, factory = await opened_service(
            permissions=provider, permission_scope=lambda connection: "site",
        )
        for grant in grants:
            provider.set("site", grant, True)
        request = OperationRequest.parse("delete", {
            "context": opened["context"], "path": path, "recursive": True, "confirmed": True,
        })
        session = factory.sessions[-1]
        try:
            if allowed:
                await service.operate(request)
                assert session.remove.await_count == 1
                assert session.remove.call_args.args[:2] == (CONNECTION["root"], path)
            else:
                with pytest.raises(management.ManagementError) as error:
                    await service.operate(request)
                assert error.value.code == "management_blocked"
                session.remove.assert_not_awaited()
        finally:
            await service.aclose()

    asyncio.run(run())


def test_move_requires_destination_parent_and_rename_transports_directory_grants():
    async def run():
        provider = MemoryPermissions()
        service, opened, factory = await opened_service(
            permissions=provider, permission_scope=lambda connection: "site",
        )
        key, session = opened["context"], factory.sessions[-1]
        provider.set("site", "folder", True)
        provider.set("site", "folder/child", True)
        try:
            await service.operate(OperationRequest.parse("rename", {
                "context": key, "path": "folder", "name": "renamed",
            }))
            assert provider.get("site") == {"renamed", "renamed/child"}
            session.move.assert_awaited_once()
            assert session.move.call_args.args == (CONNECTION["root"], "folder", "renamed")
            assert callable(session.move.call_args.kwargs["authorize_source"])
            provider.set("site", "", True)
            request = OperationRequest.parse("move", {
                "context": key, "path": "file.txt", "destination": "destination/file.txt",
            })
            with pytest.raises(management.ManagementError):
                await service.operate(request)
            assert session.move.await_count == 1
            provider.set("site", "destination", True)
            await service.operate(request)
            assert session.move.await_count == 2
        finally:
            await service.aclose()

    asyncio.run(run())


def test_recursive_delete_authorization_rejects_ungranted_child_before_changes():
    async def run():
        provider = MemoryPermissions()
        service, opened, factory = await opened_service(
            permissions=provider, permission_scope=lambda connection: "site",
        )
        removed = []
        provider.set("site", "folder", True)

        async def remove(root, path, *, recursive, authorize_directory):
            assert recursive is True
            for directory in ["folder", "folder/child"]:
                authorize_directory(directory)
            removed.append(path)

        factory.sessions[-1].remove = remove
        request = OperationRequest.parse("delete", {
            "context": opened["context"], "path": "folder", "recursive": True, "confirmed": True,
        })
        try:
            with pytest.raises(BrowserError) as error:
                await service.operate(request)
            assert error.value.code == "management_blocked"
            assert removed == [] and provider.get("site") == {"folder"}
            provider.set("site", "folder/child", True)
            await service.operate(request)
            assert removed == ["folder"] and provider.get("site") == set()
        finally:
            await service.aclose()

    asyncio.run(run())


def test_permission_revoke_is_immediate_while_remote_operation_slot_is_busy():
    async def run():
        service, opened, factory = await opened_service()
        key = opened["context"]
        await service.set_permissions(permission_request(key, "folder"))
        factory.sessions[-1].management_kind.reset_mock()
        assert service._slot.acquire(blocking=False)
        try:
            revoked = await service.set_permissions(permission_request(key, "folder", False))
            assert revoked["editable"] is False and revoked["editable_paths"] == []
            factory.sessions[-1].management_kind.assert_not_awaited()
            with pytest.raises(BrowserError) as error:
                await service.set_permissions(permission_request(key, "folder"))
            assert error.value.code == "busy" and service._slot.locked()
        finally:
            service._slot.release()
            await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("overwrite", [1, "true", None])
def test_upload_overwrite_metadata_requires_boolean(overwrite):
    with pytest.raises((BrowserError, ValueError)):
        OperationRequest.parse("upload", {
            "context": "a" * 32, "path": "folder", "name": "file.txt", "size": 4,
            "overwrite": overwrite,
        })


def test_overwrite_requires_exact_parent_grant_before_consuming_upload():
    async def run():
        provider = MemoryPermissions()
        service, opened, factory = await opened_service(
            permissions=provider, permission_scope=lambda connection: "site",
        )
        key, session = opened["context"], factory.sessions[-1]
        consumed, published = [], []

        async def chunks():
            consumed.append(True)
            yield b"data"

        async def upload(root, path, stream, *, before_publish, overwrite=False):
            assert overwrite is True
            data = b"".join([chunk async for chunk in stream])
            before_publish()
            published.append(data)
            return {"path": path, "size": len(data)}

        session.upload = AsyncMock(side_effect=upload)
        request = OperationRequest.parse("upload", {
            "context": key, "path": "folder", "name": "file.txt", "size": 4, "overwrite": True,
        })
        provider.set("site", "", True)
        try:
            with pytest.raises(management.ManagementError):
                await service.operate(request, chunks())
            assert not consumed
            session.upload.assert_not_awaited()
            provider.set("site", "folder", True)
            await service.operate(request, chunks())
            assert consumed == [True] and published == [b"data"]
        finally:
            await service.aclose()

    asyncio.run(run())


def test_overwrite_rechecks_folder_grant_before_publish():
    async def run():
        provider = MemoryPermissions()
        service, opened, factory = await opened_service(
            permissions=provider, permission_scope=lambda connection: "site",
        )
        published = []
        provider.set("site", "folder", True)

        async def chunks():
            yield b"data"

        async def upload(root, path, stream, *, before_publish, overwrite=False):
            data = b"".join([chunk async for chunk in stream])
            provider.set("site", "folder", False)
            before_publish()
            published.append(data)
            return {"path": path, "size": len(data)}

        factory.sessions[-1].upload = upload
        request = OperationRequest.parse("upload", {
            "context": opened["context"], "path": "folder", "name": "file.txt", "size": 4,
            "overwrite": True,
        })
        try:
            with pytest.raises(BrowserError) as error:
                await service.operate(request, chunks())
            assert error.value.code == "management_blocked"
            assert published == []
        finally:
            await service.aclose()

    asyncio.run(run())


@pytest.fixture
def permission_client():
    runner = AsyncMock(return_value=CommandResult(0, listing_payload(), b""))
    factory = SessionFactory(runner)

    async def connect(connection):
        session = await factory(connection)
        prepare_session(session)
        return session

    service = BrowserService(connect)
    app.dependency_overrides[get_browser] = lambda: service
    try:
        with TestClient(app, base_url=ORIGIN) as client:
            token = client.get("/api/ssh/token", headers={"X-SSHIFT-Request": "1"}).json()["token"]
            yield client, service, factory, {"Origin": ORIGIN, "X-SSHIFT-Token": token}
    finally:
        app.dependency_overrides.clear()


def test_local_permission_api_checks_confirmation_revoke_and_context(permission_client):
    client, service, factory, headers = permission_client
    key = client.post("/api/files/open", json=CONNECTION, headers=headers).json()["context"]
    data = {"context": key, "path": "folder", "enabled": True, "confirmation": CONFIRMATION}
    for confirmation in ["", "편집권한추가", CONFIRMATION + " "]:
        response = client.post("/api/files/permissions", json={**data, "confirmation": confirmation}, headers=headers)
        assert response.status_code == 400
    factory.sessions[-1].management_kind.assert_not_awaited()
    assert client.post("/api/files/permissions", json=data, headers=headers).status_code == 200
    assert client.post("/api/files/list", json={"context": key, "path": ""}, headers=headers).json()["editable_paths"] == ["folder"]
    response = client.post("/api/files/permissions", json={**data, "enabled": False, "confirmation": ""}, headers=headers)
    assert response.status_code == 200
    assert client.post("/api/files/list", json={"context": key, "path": "folder"}, headers=headers).json()["editable"] is False
    assert client.post("/api/files/permissions", json={**data, "context": "a" * 32}, headers=headers).status_code == 410
    assert not service._slot.locked()


@pytest.mark.parametrize("body", [
    b'{"context":"a","context":"b","path":"","enabled":true,"confirmation":""}',
    b"not json",
])
def test_permission_api_retains_json_duplicate_and_parsing_boundaries(permission_client, body):
    client, _, factory, headers = permission_client
    response = client.post("/api/files/permissions", content=body, headers={**headers, "Content-Type": "application/json"})
    assert response.status_code == 400 and not factory.sessions


def hosted_client(web):
    application = create_app(web.settings, sender=web.mail, clock=lambda: web.now[0])
    runner = AsyncMock(return_value=CommandResult(0, listing_payload(), b""))
    factory = SessionFactory(runner)

    async def connect(site, connection):
        session = await factory(connection)
        prepare_session(session)
        return session

    application.state.browser.connector.connect = connect
    return application, factory


def hosted_login(web, client, email):
    token, user = web.signup(email)
    client.cookies.set(COOKIE, token, domain="sshift.example.com", path="/")
    return token, {"Origin": HOSTED_ORIGIN, "X-SSHIFT-CSRF": user.csrf}


def test_hosted_permissions_remain_owner_bound_and_restore_after_app_restart(web):
    application, factory = hosted_client(web)
    with TestClient(application, base_url=HOSTED_ORIGIN) as client:
        token, headers = hosted_login(web, client, "owner@example.com")
        site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
        key = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()["context"]
        data = {"context": key, "path": "folder", "enabled": True, "confirmation": CONFIRMATION}
        assert client.post("/api/files/permissions", json=data, headers={"Origin": HOSTED_ORIGIN}).status_code == 403
        assert client.post("/api/files/permissions", json=data, headers=headers).status_code == 200
        calls = factory.sessions[-1].management_kind.await_count
        _, other_headers = hosted_login(web, client, "admin@example.com")
        assert client.post("/api/files/permissions", json={**data, "enabled": False, "confirmation": ""}, headers=other_headers).status_code == 410
        assert factory.sessions[-1].management_kind.await_count == calls
        client.cookies.set(COOKIE, token, domain="sshift.example.com", path="/")
        assert client.post("/api/files/close", json={"context": key}, headers=headers).status_code == 200
        reopened = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()
        assert reopened["editable_paths"] == ["folder"]
        other_site = client.post("/api/sites", json={**web.data, "name": "other"}, headers=headers).json()["site"]
        assert client.post(f"/api/sites/{other_site['id']}/open", json={}, headers=headers).json()["editable_paths"] == []

    restarted, _ = hosted_client(web)
    with TestClient(restarted, base_url=HOSTED_ORIGIN) as client:
        client.cookies.set(COOKIE, token, domain="sshift.example.com", path="/")
        restored = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()
        assert restored["editable_paths"] == ["folder"]
        assert client.post("/api/files/permissions", json={
            **data, "context": restored["context"], "enabled": False, "confirmation": "",
        }, headers=headers).status_code == 200

    restored_application, _ = hosted_client(web)
    with TestClient(restored_application, base_url=HOSTED_ORIGIN) as client:
        client.cookies.set(COOKIE, token, domain="sshift.example.com", path="/")
        assert client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()["editable_paths"] == []


@pytest.mark.parametrize("operation", ["delete", "rename"])
def test_file_replaced_by_directory_cannot_use_parent_grant(operation):
    async def run():
        provider = MemoryPermissions()
        service, opened, factory = await opened_service(
            permissions=provider, permission_scope=lambda connection: "site",
        )
        provider.set("site", "", True)
        changed = []
        session = factory.sessions[-1]
        session.management_kind = AsyncMock(return_value="file")

        async def remove(root, path, *, recursive, authorize_directory):
            authorize_directory(path)
            changed.append(path)

        async def move(root, source, destination, *, authorize_source):
            authorize_source("directory")
            changed.append(source)

        session.remove, session.move = remove, move
        data = {"context": opened["context"], "path": "folder"}
        data.update({"recursive": True, "confirmed": True} if operation == "delete"
                    else {"name": "renamed"})
        try:
            with pytest.raises(BrowserError) as error:
                await service.operate(OperationRequest.parse(operation, data))
            assert error.value.code == "management_blocked"
            assert changed == [] and provider.get("site") == {""}
        finally:
            await service.aclose()

    asyncio.run(run())


def test_local_permission_lookups_do_not_create_state_and_private_paths_fail_closed(tmp_path):
    import os
    import stat

    directory = tmp_path / "local-permissions"
    provider = LocalPermissions(directory)
    assert provider.get("site") == set() and not directory.exists()
    provider.set("site", "folder", True)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(provider.path.stat().st_mode) == 0o600
    provider.path.chmod(0o644)
    with pytest.raises(management.ManagementError) as error:
        provider.get("site")
    assert error.value.code == "permission_store" and error.value.status == 503
    provider.path.chmod(0o600)
    linked = tmp_path / "linked"
    os.symlink(directory, linked)
    with pytest.raises(management.ManagementError):
        LocalPermissions(linked).get("site")


@pytest.mark.parametrize("endpoint", ["open", "list"])
def test_local_browse_reports_permission_store_failure_as_bounded_error(endpoint):
    class BrokenPermissions(MemoryPermissions):
        def get(self, scope):
            raise management.ManagementError("permission_store", "권한 저장 상태를 확인하세요.", 503)

    runner = AsyncMock(return_value=CommandResult(0, listing_payload(), b""))
    factory = SessionFactory(runner)
    service = BrowserService(factory)
    app.dependency_overrides[get_browser] = lambda: service
    try:
        with TestClient(app, base_url=ORIGIN) as client:
            headers = {"Origin": ORIGIN, "X-SSHIFT-Token": client.get("/api/ssh/token", headers={"X-SSHIFT-Request": "1"}).json()["token"]}
            if endpoint == "open":
                service.permissions = BrokenPermissions()
                data = CONNECTION
            else:
                opened = client.post("/api/files/open", json=CONNECTION, headers=headers).json()
                service.permissions = BrokenPermissions()
                data = {"context": opened["context"], "path": ""}
            response = client.post("/api/files/" + endpoint, json=data, headers=headers)
            assert response.status_code == 503 and response.json()["code"] == "permission_store"
            assert not service._slot.locked()
    finally:
        app.dependency_overrides.clear()
        asyncio.run(service.aclose())
