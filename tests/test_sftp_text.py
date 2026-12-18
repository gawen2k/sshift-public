"""Text editing uses a memory SFTP peer, with no real SSH or user files."""

import asyncio
import re
import stat
import struct

import pytest
from test_sftp import ManagementServer, attrs, connect, take_string

from sshift import sftp
from sshift.folder_permissions import MemoryPermissions
from sshift.ssh_browser import BrowseRequest, BrowserError, BrowserService
from sshift.ssh_diagnostics import ConnectionRequest
from sshift.text_editor import SaveRequest


def editor_server(content=b"original", mode=0o640):
    server = ManagementServer()
    server.extensions.append((b"posix-rename@openssh.com", b"1"))
    server.add_file(b"/data/.env", content, mode=mode)
    return server


@pytest.mark.parametrize("content", [b"", b"\xef\xbb\xbfKEY=value\r\n", b"x" * sftp.TEXT_LIMIT],
                         ids=["empty", "bom-crlf", "one-mib"])
def test_text_snapshot_and_repeated_atomic_saves_preserve_original_mode(monkeypatch, content):
    async def run():
        server = editor_server(content, 0o750)
        session, _, _ = await connect(monkeypatch, server)
        data, revision = await session.read_text("/data", ".env")
        assert data == content and re.fullmatch("[0-9a-f]{64}", revision)
        assert not server.handles and not session._busy
        for replacement in [b"changed\r\n", b""]:
            result = await session.save_text("/data", ".env", replacement, revision)
            assert result["path"] == ".env" and result["size"] == len(replacement)
            assert server.files[b"/data/.env"] == replacement
            data, revision = await session.read_text("/data", ".env")
            assert data == replacement and revision == result["revision"]
            assert struct.unpack_from(">I", server.directories[b"/data/.env"], 20)[0] == stat.S_IFREG | 0o750
        writes = [item for item in server.opened if item[1] & 2]
        assert writes and all(b".sshift-upload-" in path for path, _, _ in writes)
        assert not any(b".sshift-upload-" in path for path in server.files)
        assert not server.handles and session.alive
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("change", ["same-attributes-content", "mode", "missing"])
def test_stale_text_revision_preserves_changed_or_missing_original(monkeypatch, change):
    async def run():
        server = editor_server()
        session, _, _ = await connect(monkeypatch, server)
        _, revision = await session.read_text("/data", ".env")
        if change == "same-attributes-content":
            server.files[b"/data/.env"] = b"external"
        elif change == "mode":
            server.directories[b"/data/.env"] = attrs(stat.S_IFREG | 0o600, 8)
        else:
            server.forget_entry(b"/data/.env")
        expected = server.files.get(b"/data/.env")
        opened = len(server.opened)
        with pytest.raises(sftp.SftpError, match="file_changed"):
            await session.save_text("/data", ".env", b"mine", revision)
        assert server.files.get(b"/data/.env") == expected
        assert not any(flags & 2 for _, flags, _ in server.opened[opened:])
        assert not server.handles and not session._busy and session.alive
        await session.aclose()
    asyncio.run(run())


def test_publish_rechecks_content_even_when_remote_attributes_are_unchanged(monkeypatch):
    async def run():
        server = editor_server()
        session, _, _ = await connect(monkeypatch, server)
        _, revision = await session.read_text("/data", ".env")

        def tamper(kind, response):
            if kind == 6:
                server.files[b"/data/.env"] = b"external"
            return response

        server.tamper = tamper
        with pytest.raises(sftp.SftpError, match="file_changed"):
            await session.save_text("/data", ".env", b"mine", revision)
        assert server.files[b"/data/.env"] == b"external"
        assert not any(b".sshift-upload-" in path for path in server.files)
        assert not server.handles and not session._busy and session.alive
        await session.aclose()
    asyncio.run(run())


def test_permission_revocation_during_final_content_check_prevents_publish(monkeypatch):
    async def run():
        server = editor_server(b"x" * (sftp.TRANSFER_CHUNK + 1))
        session, _, _ = await connect(monkeypatch, server)
        _, revision = await session.read_text("/data", ".env")
        revoked = False

        def tamper(kind, response):
            nonlocal revoked
            if kind == 6:
                revoked = True
            return response

        def authorized():
            if revoked:
                raise sftp.SftpError("management_blocked")

        server.tamper = tamper
        with pytest.raises(sftp.SftpError, match="management_blocked"):
            await session.save_text("/data", ".env", b"mine", revision,
                                    before_publish=authorized)
        assert server.files[b"/data/.env"] == b"x" * (sftp.TRANSFER_CHUNK + 1)
        assert not any(b".sshift-upload-" in path for path in server.files)
        assert not server.handles and not session._busy and session.alive
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("stage", ["final-read-chunk", "before-publish"])
def test_browser_text_permission_revocation_preserves_live_session_and_original(monkeypatch, stage):
    async def run():
        original = b"x" * (sftp.TRANSFER_CHUNK + 1)
        server = editor_server(original)
        session, _, _ = await connect(monkeypatch, server)

        async def factory(connection):
            return session

        permissions = MemoryPermissions()
        permissions.set("text-site", "", True)
        service = BrowserService(factory, permissions=permissions,
                                 permission_scope=lambda connection: "text-site")
        listing = await service.open(ConnectionRequest("example", "/data"))
        context = listing["context"]
        opened = await service.read_text(BrowseRequest(context, ".env"))
        written = False
        closes_after_write = 0
        revoked = False

        def tamper(kind, response):
            nonlocal written, closes_after_write, revoked
            if kind == 6:
                written = True
            if written and kind == 4:
                closes_after_write += 1
            at_boundary = (stage == "final-read-chunk" and written and kind == 5
                           or stage == "before-publish" and closes_after_write == 2 and kind == 4)
            if at_boundary:
                permissions.set("text-site", "", False)
                revoked = True
            return response

        async def chunks():
            yield b"mine"

        server.tamper = tamper
        request = SaveRequest.parse({"context": context, "path": ".env",
                                     "revision": opened["revision"], "size": 4})
        try:
            with pytest.raises(BrowserError) as error:
                await service.save_text(request, chunks())
            assert error.value.code == "management_blocked" and error.value.status == 403
            assert revoked and server.files[b"/data/.env"] == original
            assert not any(b".sshift-upload-" in path for path in server.files)
            assert not server.handles and session.alive and not session._busy
            assert context in service._contexts and not service._slot.locked()
            # Revocation affects saving; the preserved context can still read the file.
            server.tamper = None
            again = await service.read_text(BrowseRequest(context, ".env"))
            assert again["content"] == original.decode() and again["revision"] == opened["revision"]
        finally:
            await service.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("operation", ["read", "save"])
def test_text_size_limit_is_checked_before_opening_or_writing(monkeypatch, operation):
    async def run():
        server = editor_server()
        session, _, _ = await connect(monkeypatch, server)
        if operation == "read":
            server.directories[b"/data/.env"] = attrs(stat.S_IFREG | 0o640, sftp.TEXT_LIMIT + 1)
            action = session.read_text("/data", ".env")
        else:
            action = session.save_text("/data", ".env", b"x" * (sftp.TEXT_LIMIT + 1), "0" * 64)
        with pytest.raises(sftp.SftpError, match="text_limit"):
            await action
        assert not server.opened and not server.handles
        assert not session._busy and session.alive
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["directory", "link", "special"])
def test_read_text_rejects_nonregular_files(monkeypatch, kind):
    async def run():
        server = editor_server()
        mode = {"directory": stat.S_IFDIR, "link": stat.S_IFLNK, "special": stat.S_IFIFO}[kind]
        server.directories[b"/data/.env"] = attrs(mode | 0o640, 8)
        session, _, _ = await connect(monkeypatch, server)
        with pytest.raises(sftp.SftpError, match="file_type"):
            await session.read_text("/data", ".env")
        assert not server.opened and not server.handles and session.alive
        await session.aclose()
    asyncio.run(run())


def test_text_save_requires_atomic_replace_without_fallback(monkeypatch):
    async def run():
        server = editor_server()
        session, _, _ = await connect(monkeypatch, server)
        _, revision = await session.read_text("/data", ".env")
        session.extensions.pop(b"posix-rename@openssh.com")
        opened = len(server.opened)
        with pytest.raises(sftp.SftpError, match="overwrite_unsupported"):
            await session.save_text("/data", ".env", b"mine", revision)
        assert server.files[b"/data/.env"] == b"original"
        assert len(server.opened) == opened and not server.handles and session.alive
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("path", ["", "../.env", "/data/.env", "folder/../.env"])
def test_text_paths_reject_root_absolute_and_traversal_before_sftp(monkeypatch, path):
    async def run():
        server = editor_server()
        session, _, _ = await connect(monkeypatch, server)
        before = len(server.requests)
        with pytest.raises(sftp.SftpError, match="invalid_path"):
            await session.read_text("/data", path)
        with pytest.raises(sftp.SftpError, match="invalid_path"):
            await session.save_text("/data", path, b"mine", "0" * 64)
        assert len(server.requests) == before
        await session.aclose()
    asyncio.run(run())


def test_text_read_cancellation_destroys_channel_without_close_with_pending_response(monkeypatch):
    async def run():
        server = editor_server()
        session, process, _ = await connect(monkeypatch, server)
        server.block_kind = 5
        task = asyncio.create_task(session.read_text("/data", ".env"))
        await server.blocked.wait()
        blocked = len(server.requests)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await session.aclose()
        assert process.killed and not session._busy and process.reaped
        assert len(server.requests) == blocked
    asyncio.run(run())


def test_lost_text_publish_ack_preserves_unknown_outcome_without_cleanup_or_retry(monkeypatch):
    async def run():
        server = editor_server()
        session, process, _ = await connect(monkeypatch, server)
        _, revision = await session.read_text("/data", ".env")
        server.block_kind = 200
        task = asyncio.create_task(session.save_text("/data", ".env", b"mine", revision))
        await server.blocked.wait()
        assert take_string(server.requests[-1][5:])[0] == b"posix-rename@openssh.com"
        blocked = len(server.requests)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await session.aclose()
        assert process.killed and not session._busy
        assert len(server.requests) == blocked
        assert server.files[b"/data/.env"] == b"original"
    asyncio.run(run())
