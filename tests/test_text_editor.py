"""UTF-8 editing boundaries and slot/grant lifecycle with a memory-only SFTP double."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from sftp_support import SessionFactory

from sshift import management, text_editor
from sshift.management import ManagementError
from sshift.sftp import SftpError
from sshift.ssh_browser import BrowseRequest, BrowserError, BrowserService
from sshift.ssh_diagnostics import CommandResult, ConnectionRequest

REVISION = "a" * 64


@pytest.mark.parametrize("content", [b"", b"API_KEY=example\n", "한글\t본문\r\n".encode(),
                                     b"\xef\xbb\xbf# title\r\ntext\r\n"])
def test_decode_preserves_utf8_bom_and_newlines(content):
    assert text_editor.decode_content(content).encode("utf-8") == content


@pytest.mark.parametrize("content", [b"\xff", b"a\x00b", b"\x01", b"\x7f", b"\x1b[31m"])
def test_binary_content_is_rejected_without_echoing_it(content):
    with pytest.raises(ManagementError) as error:
        text_editor.decode_content(content)
    assert error.value.code == "text_encoding" and error.value.status == 422


def test_decode_counts_utf8_bytes_at_exact_limit():
    assert len(text_editor.decode_content(b"x" * text_editor.TEXT_LIMIT)) == text_editor.TEXT_LIMIT
    with pytest.raises(ManagementError) as error:
        text_editor.decode_content(b"x" * (text_editor.TEXT_LIMIT + 1))
    assert error.value.code == "text_limit" and error.value.status == 413


@pytest.mark.parametrize("change", [{"path": ""}, {"path": "../outside"}, {"path": "/outside"},
                                    {"path": "folder//file"}, {"cursor": "a" * 32},
                                    {"root": "/outside"}, {"context": "wrong"}])
def test_read_request_rejects_unsafe_paths_and_overrides(change):
    with pytest.raises((ValueError, BrowserError)):
        text_editor.read_request({"context": "a" * 32, "path": ".env", **change})


@pytest.mark.parametrize("change", [{"revision": ""}, {"revision": "A" * 64},
                                    {"revision": "a" * 63}, {"size": True}, {"size": -1},
                                    {"size": "4"}, {"root": "/outside"}, {"overwrite": True}])
def test_save_request_is_strict(change):
    with pytest.raises((ValueError, BrowserError)):
        text_editor.SaveRequest.parse({"context": "a" * 32, "path": ".env",
                                       "revision": REVISION, "size": 4, **change})


def test_save_request_bounds_advertised_size():
    with pytest.raises(ManagementError) as error:
        text_editor.SaveRequest.parse({"context": "a" * 32, "path": ".env",
                                       "revision": REVISION, "size": text_editor.TEXT_LIMIT + 1})
    assert error.value.code == "text_limit"


async def opened_service():
    runner = AsyncMock(return_value=CommandResult(
        0, b'SSHIFT_LIST_V1\0{"version":1,"entries":[]}\0', b""))
    factory = SessionFactory(runner)
    service = BrowserService(factory, permission_scope=lambda connection: "scope")
    opened = await service.open(ConnectionRequest("oci-test", "/srv/project"))
    return service, opened["context"], factory.sessions[0]


def test_read_has_no_edit_grant_requirement_and_checks_each_read_boundary():
    async def run():
        service, key, session = await opened_service()
        source = b"\xef\xbb\xbfKEY=value\r\n"
        checks = []

        async def reading(root, path, *, verify):
            assert root == "/srv/project" and path == ".env"
            assert service._slot.locked()
            verify()
            return source, REVISION

        session.read_text = reading
        try:
            result = await service.read_text(BrowseRequest(key, ".env"), lambda: checks.append(True))
            assert result == {"context": key, "path": ".env", "content": source.decode(),
                              "revision": REVISION, "size": len(source)}
            assert len(checks) >= 3 and not service._slot.locked()
        finally:
            await service.aclose()

    asyncio.run(run())


def test_save_requires_exact_parent_before_consuming_body_or_sending_sftp():
    async def run():
        service, key, session = await opened_service()
        session.save_text = AsyncMock()
        consumed = []

        async def chunks():
            consumed.append(True)
            yield b"text"

        request = text_editor.SaveRequest(key, "folder/file.txt", REVISION, 4)
        try:
            service.permissions.set("scope", "", True)
            with pytest.raises(ManagementError) as error:
                await service.save_text(request, chunks())
            assert error.value.code == "management_blocked"
            assert not consumed and not service._slot.locked()
            session.save_text.assert_not_awaited()
        finally:
            await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("content,declared,code", [(b"x\x00y", 3, "text_encoding"),
                                                 (b"text", 3, None), (b"text", 5, None)])
def test_invalid_save_content_never_reaches_remote(content, declared, code):
    async def run():
        service, key, session = await opened_service()
        service.permissions.set("scope", "folder", True)
        session.save_text = AsyncMock()

        async def chunks():
            yield content

        try:
            with pytest.raises(ManagementError if code else ValueError) as error:
                await service.save_text(text_editor.SaveRequest(key, "folder/a.txt", REVISION, declared),
                                        chunks())
            if code:
                assert error.value.code == code
            session.save_text.assert_not_awaited()
            assert not service._slot.locked() and key in service._contexts
        finally:
            await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["body", "publish"])
def test_revocation_during_body_or_before_publish_stops_save(phase):
    async def run():
        service, key, session = await opened_service()
        service.permissions.set("scope", "folder", True)
        published = []

        async def chunks():
            if phase == "body":
                service.permissions.set("scope", "folder", False)
            yield b"text"

        async def saving(root, path, content, revision, *, before_publish):
            service.permissions.set("scope", "folder", False)
            before_publish()
            published.append(True)
            return {}

        session.save_text = AsyncMock(side_effect=saving)
        try:
            with pytest.raises((ManagementError, BrowserError)) as error:
                await service.save_text(text_editor.SaveRequest(key, "folder/a.txt", REVISION, 4), chunks())
            assert error.value.code == "management_blocked" and not published
            assert not service._slot.locked()
            assert session.save_text.await_count == (1 if phase == "publish" else 0)
        finally:
            await service.aclose()

    asyncio.run(run())


def test_changed_file_is_reported_without_destroying_healthy_context():
    async def run():
        service, key, session = await opened_service()
        service.permissions.set("scope", "", True)
        session.save_text = AsyncMock(side_effect=SftpError("file_changed"))

        async def chunks():
            yield b"text"

        try:
            with pytest.raises(BrowserError) as error:
                await service.save_text(text_editor.SaveRequest(key, "a.txt", REVISION, 4), chunks())
            assert error.value.code == "file_changed" and error.value.status == 409
            assert session.alive and key in service._contexts and not service._slot.locked()
        finally:
            await service.aclose()

    asyncio.run(run())


def test_read_timeout_releases_slot_and_discards_context(monkeypatch):
    monkeypatch.setattr(management, "TRANSFER_TIMEOUT", 0.01)

    async def run():
        service, key, session = await opened_service()

        async def reading(*args, **kwargs):
            await asyncio.Event().wait()

        session.read_text = reading
        try:
            with pytest.raises(BrowserError) as error:
                await service.read_text(BrowseRequest(key, "a.txt"))
            assert error.value.code == "timeout"
            assert key not in service._contexts and not session.alive and not service._slot.locked()
        finally:
            await service.aclose()

    asyncio.run(run())
