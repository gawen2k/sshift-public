"""Exercise root boundaries with temporary directories and a mocked SSH transport."""

import asyncio
import json
import os
import subprocess
import sys
import threading
from unittest.mock import AsyncMock

import pytest
from legacy_probe_support import listing_command, run_listing
from legacy_remote_listing import LIST_SCRIPT
from sftp_support import SessionFactory

from sshift.ssh_browser import (
    CONTEXT_LIMIT,
    CONTEXT_TTL,
    BrowseRequest,
    BrowserError,
    BrowserService,
    OperationRequest,
    PermissionRequest,
    parse_listing,
)
from sshift.ssh_diagnostics import (
    CommandResult,
    ConnectionRequest,
    DiagnosticError,
    DiagnosticService,
)


def connection(root="/srv/project"):
    return ConnectionRequest.parse({"target": "oci-dev", "root": root})


def payload(entries=None):
    return b"SSHIFT_LIST_V1\0" + json.dumps({"version": 1, "entries": entries or []}).encode() + b"\0"


def metadata(name=b"folder", kind="directory", **kwargs):
    return {"name_hex": name.hex(), "kind": kind, "size": 3, "mtime_ns": 0, **kwargs}


def probe(root, path="", script=LIST_SCRIPT):
    # Only the remote probe runs locally in isolated Python, never an SSH process.
    return subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c", script, str(root).encode().hex(), path.encode().hex()],
        capture_output=True,
        timeout=5,
    )


def test_probe_lists_metadata_without_reading_or_changing_file_content(tmp_path):
    root = tmp_path / "한글 ' quote; $(touch injected)"
    root.mkdir()
    file = root / "<script>alert('x')</script>".replace("/", "-")
    file.write_bytes(b"unchanged")
    before = file.stat()
    (root / "child").mkdir()
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    os.mkfifo(root / "pipe")
    os.utime(file, ns=(0, 0))
    result = probe(root)
    assert result.returncode == 0 and not result.stderr
    entries = {item["name"]: item for item in parse_listing(result.stdout, "")}
    assert entries["child"]["path"] == "child"
    assert entries["link"]["kind"] == "symlink" and entries["link"]["path"] is None
    assert entries["pipe"]["kind"] == "special" and entries["pipe"]["path"] is None
    assert entries[file.name]["size"] == before.st_size
    assert entries[file.name]["modified"] == "1970-01-01T09:00:00+09:00"
    assert file.read_bytes() == b"unchanged"
    assert file.stat().st_mtime_ns == 0
    assert not (tmp_path / "injected").exists()
    assert not list(root.rglob("__pycache__"))


def test_shell_command_uses_same_host_key_options_and_quotes_only_hex_paths(tmp_path):
    root = tmp_path / "quote' ; $(touch injected)"
    root.mkdir()
    command = listing_command(connection(str(root)), "")
    assert command[-3:-1] == ["--", "oci-dev"]
    assert "StrictHostKeyChecking=yes" in command
    # The remote shell fragment is safe, including an empty relative path.
    result = subprocess.run(
        ["/bin/sh", "-c", command[-1]],
        capture_output=True,
        timeout=5,
        env={**os.environ, "PATH": str(os.path.dirname(sys.executable))},
    )
    assert result.returncode == 0
    assert parse_listing(result.stdout, "") == []
    assert not (tmp_path / "injected").exists()


@pytest.mark.parametrize("kind,code", [("missing", 41), ("file", 41), ("symlink", 44), ("ancestor", 44)])
def test_root_and_navigation_links_are_rejected(tmp_path, kind, code):
    root = tmp_path / "root"
    actual = tmp_path / "actual"
    actual.mkdir()
    (actual / "child").mkdir()
    if kind == "file":
        root.write_text("not a folder")
    elif kind in {"symlink", "ancestor"}:
        root.symlink_to(actual, target_is_directory=True)
        if kind == "ancestor":
            root = root / "child"
    result = probe(root)
    assert result.returncode == code and result.stdout == b""
    actual.joinpath("escape").symlink_to(tmp_path, target_is_directory=True)
    assert probe(actual, "escape").returncode == 44


def test_descriptor_is_not_redirected_by_ancestor_replacement(tmp_path):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "chosen.txt").write_text("chosen")
    (outside / "outside-secret").write_text("outside")
    hook = f'''import os
original_open = os.open
def replaced_open(path, flags, *args, **kwargs):
    if path == b".":
        os.rename({str(root)!r}, {str(tmp_path / 'moved')!r})
        os.symlink({str(outside)!r}, {str(root)!r})
    return original_open(path, flags, *args, **kwargs)
os.open = replaced_open
os.supports_dir_fd = os.supports_dir_fd | {{replaced_open}}
'''
    result = probe(root, script=hook + LIST_SCRIPT)
    assert result.returncode == 0
    assert [item["name"] for item in parse_listing(result.stdout, "")] == ["chosen.txt"]


def test_unusual_names_are_visible_but_unsafe_directory_names_are_not_navigable(tmp_path):
    (tmp_path / "new\nline").mkdir()
    (tmp_path / "a\u202eb").mkdir()
    os.mkdir(os.fsencode(tmp_path) + b"/invalid-\xff")
    (tmp_path / "공백 ' quote").mkdir()
    entries = parse_listing(probe(tmp_path).stdout, "parent")
    safe = next(item for item in entries if item["name"] == "공백 ' quote")
    assert safe["path"] == "parent/공백 ' quote"
    unsafe = [item for item in entries if item is not safe]
    assert len(unsafe) == 3 and all(item["path"] is None for item in unsafe)
    assert all("\n" not in item["name"] and "\u202e" not in item["name"] for item in unsafe)


def test_operation_paths_keep_file_navigation_and_unsafe_names_separate():
    entries = parse_listing(payload([
        metadata(b"file.txt", "file"), metadata("한글".encode()),
        metadata(b"bad\nname", "file"), metadata(b"invalid-\xff", "file"),
        metadata(b"link", "symlink"), metadata(b"pipe", "special"),
    ]), "parent")
    assert entries[0]["path"] is None and entries[0]["operation_path"] == "parent/file.txt"
    assert entries[1]["path"] == entries[1]["operation_path"] == "parent/한글"
    assert all(entry["operation_path"] is None for entry in entries[2:])


@pytest.mark.parametrize("operation,data", [
    ("download", {"context": "a" * 32, "path": ""}),
    ("delete", {"context": "a" * 32, "path": "", "recursive": True, "confirmed": True}),
    ("move", {"context": "a" * 32, "path": "a", "destination": "a/child"}),
    ("move", {"context": "a" * 32, "path": "a", "destination": None}),
    ("rename", {"context": "a" * 32, "path": "a", "name": "../b"}),
    ("mkdir", {"context": "a" * 32, "path": "", "name": "bad\nname"}),
    ("download", {"context": "a" * 32, "path": "file", "root": "/other"}),
    ("delete", {"context": "a" * 32, "path": "file", "recursive": True, "confirmed": False}),
])
def test_management_requests_reject_root_escapes_and_unconfirmed_deletion(operation, data):
    with pytest.raises((BrowserError, ValueError)):
        OperationRequest.parse(operation, data)


def test_download_lease_holds_slot_until_finish_or_early_abort():
    from starlette.requests import ClientDisconnect

    from sshift.download_response import DownloadResponse

    async def run():
        factory = SessionFactory(AsyncMock(return_value=CommandResult(0, payload(), b"")))
        service = BrowserService(factory)
        opened = await service.open(connection())
        key = opened["context"]

        class Remote:
            size = 4

            def __init__(self):
                self.read = AsyncMock(side_effect=[b"data", b""])
                self.aclose = AsyncMock()

        remote = Remote()
        factory.sessions[0].open_download = AsyncMock(return_value=remote)
        lease = await service.download(OperationRequest.parse("download", {"context": key, "path": "file"}))
        with pytest.raises(BrowserError) as error:
            await service.list(BrowseRequest(key, ""))
        assert error.value.code == "busy"
        assert b"".join([chunk async for chunk in lease]) == b"data"
        assert service._slot.locked()
        await lease.aclose()
        assert not service._slot.locked() and key in service._contexts
        remote.aclose.assert_awaited_once()

        remote = Remote()
        factory.sessions[0].open_download.return_value = remote
        lease = await service.download(OperationRequest.parse("download", {"context": key, "path": "file"}))
        response = DownloadResponse(lease, "file")

        async def receive():
            await asyncio.Future()

        async def send(message):
            assert message["type"] == "http.response.start"
            raise OSError("simulated disconnect before iterator starts")

        with pytest.raises(ClientDisconnect):
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
        remote.read.assert_not_awaited()
        remote.aclose.assert_awaited_once()
        assert not service._slot.locked() and key not in service._contexts

    asyncio.run(run())


@pytest.mark.parametrize("operation,data", [
    ("delete", {"path": "file", "recursive": True, "confirmed": True}),
    ("move", {"path": "file", "destination": "elsewhere"}),
    ("rename", {"path": "file", "name": "renamed"}),
])
def test_ungranted_service_never_starts_remote_mutation(operation, data):
    from sshift import management

    async def run():
        factory = SessionFactory(AsyncMock(return_value=CommandResult(0, payload(), b"")))
        service = BrowserService(factory)
        key = (await service.open(connection()))["context"]
        session = factory.sessions[0]
        session.management_kind = AsyncMock(return_value="file")
        session.move, session.remove = AsyncMock(), AsyncMock()
        request = OperationRequest.parse(operation, {"context": key, **data})
        with pytest.raises(management.ManagementError) as error:
            await service.operate(request)
        assert error.value.code == "management_blocked"
        session.management_kind.assert_not_awaited()
        session.move.assert_not_awaited()
        session.remove.assert_not_awaited()
        assert not service._slot.locked()
        await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["mkdir", "upload"])
@pytest.mark.parametrize("closed", [False, True])
def test_management_failure_distinguishes_closed_channel_from_healthy_failure(operation, closed):
    from sshift.sftp import SftpError

    async def run():
        factory = SessionFactory(AsyncMock(return_value=CommandResult(0, payload(), b"")))
        service = BrowserService(factory)
        key = (await service.open(connection()))["context"]
        session = factory.sessions[0]

        async def failed(root, path, *args, **kwargs):
            if closed:
                session.close()
            raise SftpError("operation_failed")

        setattr(session, operation, failed)
        data = {"context": key, "path": "", "name": "new"}
        if operation == "upload":
            data["size"] = 4

        async def chunks():
            yield b"data"

        with pytest.raises(BrowserError) as error:
            await service.operate(OperationRequest.parse(operation, data), chunks() if operation == "upload" else None)
        assert error.value.code == ("connection_lost" if closed else "operation_failed")
        assert error.value.status == (410 if closed else 422)
        assert (key in service._contexts) is not closed
        assert not service._slot.locked()
        await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("limit", ["idle", "total"])
@pytest.mark.parametrize("spec_version", ["2.0", "2.4"])
def test_download_response_bounds_backpressure_and_releases_slot(monkeypatch, limit, spec_version):
    from sshift import management
    from sshift.download_response import DownloadResponse

    monkeypatch.setattr(management, "TRANSFER_IDLE_TIMEOUT", 0.01 if limit == "idle" else 1)
    monkeypatch.setattr(management, "TRANSFER_TIMEOUT", 0.01 if limit == "total" else 1)

    async def run():
        factory = SessionFactory(AsyncMock(return_value=CommandResult(0, payload(), b"")))
        service = BrowserService(factory)
        key = (await service.open(connection()))["context"]
        remote = AsyncMock()
        remote.size = 4
        remote.read.side_effect = [b"data", b""]
        factory.sessions[0].open_download = AsyncMock(return_value=remote)
        lease = await service.download(OperationRequest.parse("download", {"context": key, "path": "file"}))

        async def receive():
            await asyncio.Future()

        async def send(message):
            if message["type"] == "http.response.body":
                await asyncio.Future()

        with pytest.raises(BrowserError) as error:
            await DownloadResponse(lease, "file")(
                {"type": "http", "asgi": {"spec_version": spec_version}}, receive, send,
            )
        assert error.value.code == "timeout"
        remote.aclose.assert_awaited_once()
        assert not service._slot.locked() and key not in service._contexts

    asyncio.run(run())


def test_cancelled_response_releases_remote_handle_and_shared_slot():
    from sshift.download_response import DownloadResponse

    async def run():
        factory = SessionFactory(AsyncMock(return_value=CommandResult(0, payload(), b"")))
        service = BrowserService(factory)
        key = (await service.open(connection()))["context"]
        remote = AsyncMock()
        remote.size = 4
        remote.read.side_effect = [b"data", b""]
        factory.sessions[0].open_download = AsyncMock(return_value=remote)
        lease = await service.download(OperationRequest.parse("download", {"context": key, "path": "file"}))
        started = asyncio.Event()

        async def receive():
            await asyncio.Future()

        async def send(message):
            if message["type"] == "http.response.body":
                started.set()
                await asyncio.Future()

        task = asyncio.create_task(DownloadResponse(lease, "file")(
            {"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send,
        ))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        remote.aclose.assert_awaited_once()
        assert not service._slot.locked() and key not in service._contexts

    asyncio.run(run())


def test_granted_service_dispatches_verified_upload_and_mutations():
    async def run():
        factory = SessionFactory(AsyncMock(return_value=CommandResult(0, payload(), b"")))
        service = BrowserService(factory)
        key = (await service.open(connection()))["context"]
        session = factory.sessions[0]
        session.management_kind = AsyncMock(side_effect=lambda root, path:
                                            "directory" if path in {"", "folder"} else "file")
        session.mkdir, session.move, session.remove = AsyncMock(), AsyncMock(), AsyncMock()
        checks = []
        for path in ["", "folder"]:
            await service.set_permissions(PermissionRequest.parse({
                "context": key, "path": path, "enabled": True, "confirmation": "편집 권한 추가",
            }))

        async def upload(root, path, chunks, *, before_publish):
            assert root == "/srv/project" and path == "file.txt"
            assert b"".join([chunk async for chunk in chunks]) == b"data"
            before_publish()
            return {"path": path, "size": 4}

        session.upload = upload

        async def chunks():
            yield b"da"
            yield b"ta"

        request = OperationRequest.parse("upload", {"context": key, "path": "", "name": "file.txt", "size": 4})
        result = await service.operate(request, chunks(), lambda: checks.append(True))
        assert result == {"path": "file.txt", "size": 4} and len(checks) >= 5
        for op, data in [
            ("mkdir", {"path": "", "name": "folder"}),
            ("move", {"path": "file.txt", "destination": "folder/file.txt"}),
            ("rename", {"path": "folder/file.txt", "name": "renamed.txt"}),
            ("delete", {"path": "folder", "recursive": True, "confirmed": True}),
        ]:
            await service.operate(OperationRequest.parse(op, {"context": key, **data}))
        session.mkdir.assert_awaited_once_with("/srv/project", "folder")
        assert session.move.await_count == 2
        assert session.remove.await_count == 1
        assert session.remove.call_args.args == ("/srv/project", "folder")
        assert session.remove.call_args.kwargs["recursive"] is True
        assert callable(session.remove.call_args.kwargs["authorize_directory"])
        assert not service._slot.locked()
        await service.aclose()

    asyncio.run(run())


def test_entry_limit_is_an_error_without_a_partial_listing(tmp_path):
    for index in range(2001):
        (tmp_path / str(index)).touch()
    result = probe(tmp_path)
    assert result.returncode == 47 and not result.stdout


def test_changed_entry_is_an_error_without_partial_results(tmp_path):
    (tmp_path / "removed").touch()
    hook = '''import os
original_stat = os.stat
def vanished_stat(path, *args, **kwargs):
    if path == b"removed":
        raise FileNotFoundError()
    return original_stat(path, *args, **kwargs)
os.stat = vanished_stat
os.supports_dir_fd = os.supports_dir_fd | {vanished_stat}
os.supports_follow_symlinks = os.supports_follow_symlinks | {vanished_stat}
'''
    result = probe(tmp_path, script=hook + LIST_SCRIPT)
    assert result.returncode == 46 and not result.stdout


def test_browse_request_accepts_only_a_32_character_cursor():
    context, cursor = "a" * 32, "b" * 32
    parsed = BrowseRequest.parse({"context": context, "path": "folder", "cursor": cursor})
    assert parsed == BrowseRequest(context, "folder", cursor)
    assert BrowseRequest.parse({"context": context, "path": ""}).cursor is None
    assert BrowseRequest.parse({"context": context, "path": ""}).directories is False
    folders = BrowseRequest.parse({"context": context, "path": "a", "cursor": cursor, "directories": True})
    assert folders == BrowseRequest(context, "a", cursor, True)
    for payload in (
        {"context": context, "path": "", "directories": False},
        {"context": context, "path": "", "directories": 1},
        {"context": context, "path": "", "cursor": "short"},
        {"context": context, "path": "", "cursor": cursor, "extra": 1},
        {"context": context, "cursor": cursor},
    ):
        with pytest.raises(ValueError):
            BrowseRequest.parse(payload)


@pytest.mark.parametrize("path", ["/outside", "../outside", "a/../b", "a//b", ".", "a/", "a\x00", "a\u202e", "한" * 342])
def test_path_validation_rejects_escape_and_unsafe_input(path):
    with pytest.raises(BrowserError) as error:
        BrowseRequest.parse({"context": "a" * 32, "path": path})
    assert error.value.code == "invalid_path"


@pytest.mark.parametrize(
    "entry",
    [
        metadata(b".."), metadata(b"a/b"), metadata(b"a\0b"), metadata(name_hex="ff ff"),
        metadata(name_hex="f"), metadata(name_hex=""), metadata(kind="unknown"),
        metadata(size=True), metadata(size=-1), metadata(mtime_ns=float("nan")),
        metadata(mtime_ns=2**63), {**metadata(), "extra": "secret"},
    ],
)
def test_untrusted_metadata_is_strictly_validated(entry):
    with pytest.raises(DiagnosticError) as error:
        parse_listing(payload([entry]), "")
    assert error.value.code == "invalid_response"
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    "output",
    [b"login banner" + payload(), payload() + b"extra", b"SSHIFT_LIST_V1\0{}\0",
     b'SSHIFT_LIST_V1\0{"version":1,"version":1,"entries":[]}\0',
     b"SSHIFT_LIST_V1\0" + b"[" * 3000 + b"\0", payload([metadata(), metadata()])],
)
def test_invalid_or_duplicate_protocol_is_rejected(output):
    with pytest.raises(DiagnosticError):
        parse_listing(output, "")


def test_context_binds_target_root_and_expires_without_an_ssh_request():
    async def scenario():
        now = [0.0]
        runner = AsyncMock(return_value=CommandResult(0, payload([metadata()]), b""))
        service = BrowserService(SessionFactory(runner), clock=lambda: now[0])
        opened = await service.open(connection())
        request = BrowseRequest.parse({"context": opened["context"], "path": "folder"})
        child = await service.list(request)
        assert child["parent"] == "" and child["path"] == "folder"
        assert runner.call_args.args[0][-2] == "oci-dev"
        assert "/srv/project".encode().hex() in runner.call_args.args[0][-1]
        assert "folder".encode().hex() in runner.call_args.args[0][-1]
        now[0] += CONTEXT_TTL
        with pytest.raises(BrowserError) as error:
            await service.list(request)
        assert error.value.code == "context_expired" and runner.await_count == 2
    asyncio.run(scenario())


def test_context_capacity_close_and_expiry_are_bounded():
    async def scenario():
        now = [0.0]
        runner = AsyncMock(return_value=CommandResult(0, payload(), b""))
        service = BrowserService(SessionFactory(runner), clock=lambda: now[0])
        opened = [await service.open(connection()) for _ in range(CONTEXT_LIMIT)]
        with pytest.raises(BrowserError) as error:
            await service.open(connection())
        assert error.value.code == "context_limit" and runner.await_count == CONTEXT_LIMIT
        service.close(opened[0]["context"])
        service.close(opened[0]["context"])
        await service.open(connection())
        now[0] += CONTEXT_TTL
        await service.open(connection())
        assert len(service._contexts) == 1
    asyncio.run(scenario())


def test_cancellation_releases_shared_diagnostic_browser_slot():
    async def scenario():
        started = asyncio.Event()
        slot = threading.Lock()
        async def pending(command):
            started.set()
            await asyncio.Future()
        service = BrowserService(SessionFactory(pending), slot=slot)
        diagnostic = DiagnosticService(AsyncMock(), slot=slot)
        task = asyncio.create_task(service.open(connection()))
        await started.wait()
        with pytest.raises(DiagnosticError) as error:
            await diagnostic.diagnose(connection())
        assert error.value.code == "busy"
        with pytest.raises(BrowserError):
            await service.open(connection())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert slot.acquire(blocking=False)
        slot.release()
        assert service._contexts == {}
    asyncio.run(scenario())


@pytest.mark.parametrize("code,expected", [(45, "remote_unsupported"), (46, "directory_changed"), (47, "listing_limit"), (44, "root_symlink"), (42, "root_permission"), (127, "remote_unsupported")])
def test_remote_errors_are_fixed_and_do_not_create_contexts(code, expected):
    async def scenario():
        runner = AsyncMock(return_value=CommandResult(code, b"secret", b"secret"))
        service = BrowserService(SessionFactory(runner))
        with pytest.raises((BrowserError, DiagnosticError)) as error:
            await service.open(connection())
        assert error.value.code == expected
        assert "secret" not in str(error.value) and service._contexts == {}
    asyncio.run(scenario())


def test_listing_transport_keeps_timeout_cleanup_and_its_own_output_cap(monkeypatch):
    runner = AsyncMock(return_value=CommandResult(0, payload(), b""))
    monkeypatch.setattr("legacy_probe_support.run_ssh", runner)
    asyncio.run(run_listing(["mock-ssh"]))
    runner.assert_awaited_once_with(["mock-ssh"], stdout_limit=2 * 1024 * 1024)
