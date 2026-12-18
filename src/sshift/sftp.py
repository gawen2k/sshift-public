"""Bounded SFTP v3 over a persistent, caller-configured OpenSSH process.

The browser also exposes bounded regular-file downloads. Write primitives remain
behind the application's management gate. Path checks reject symlink traversal but SFTP has no openat
or no-follow directory operation: a cooperating remote filesystem is required.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import signal
import stat
import struct
import subprocess
import unicodedata
from collections.abc import AsyncIterable, Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

from sshift.ssh_diagnostics import CommandResult, ssh_failure
from sshift.ssh_storage import Storage

TIMEOUT_SECONDS = 15
PACKET_LIMIT = 262144
LIST_OUTPUT_LIMIT = 2 * 1024 * 1024
STDERR_LIMIT = 16384
ENTRY_LIMIT = 2000
FINGERPRINT_RESERVE = 4096
MOUNTINFO_LIMIT = 1024 * 1024
STORAGE_LIMIT = 128
TRANSFER_LIMIT = 64 * 1024 * 1024
TEXT_LIMIT = 1024 * 1024
TRANSFER_CHUNK = 32768
TRANSFER_TIMEOUT = 600
MANAGEMENT_OUTPUT_LIMIT = 8 * 1024 * 1024
DELETE_ENTRY_LIMIT = 10000
DELETE_DEPTH_LIMIT = 16
VIRTUAL_FILESYSTEMS = {
    b"proc", b"sysfs", b"devtmpfs", b"devpts", b"tmpfs", b"cgroup", b"cgroup2",
    b"securityfs", b"debugfs", b"tracefs", b"pstore", b"configfs", b"mqueue",
    b"hugetlbfs", b"fusectl", b"autofs", b"binfmt_misc", b"rpc_pipefs", b"nsfs",
}
T = TypeVar("T")
MountTable = list[tuple[bytes, bytes]]
StorageList = list[Storage]
FATAL_ERRORS = {"invalid_response", "output_limit", "connection_lost"}


class SftpError(Exception):
    """A fixed error code; remote strings must never cross the HTTP boundary."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _u32(value: int) -> bytes:
    return struct.pack(">I", value)


def _string(value: bytes) -> bytes:
    return _u32(len(value)) + value


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data, self.offset = data, 0

    def take(self, size: int) -> bytes:
        if size < 0 or size > len(self.data) - self.offset:
            raise SftpError("invalid_response")
        start = self.offset
        self.offset += size
        return self.data[start:self.offset]

    def u32(self) -> int:
        return struct.unpack(">I", self.take(4))[0]

    def u64(self) -> int:
        return struct.unpack(">Q", self.take(8))[0]

    def string(self, limit: int = PACKET_LIMIT) -> bytes:
        size = self.u32()
        if size > limit:
            raise SftpError("invalid_response")
        return self.take(size)

    def end(self) -> None:
        if self.offset != len(self.data):
            raise SftpError("invalid_response")


@dataclass(frozen=True)
class _Attrs:
    size: int | None
    permissions: int | None
    mtime: int | None
    uid: int | None
    gid: int | None


def _text_revision(content_digest: bytes, attributes: _Attrs) -> str:
    metadata = json.dumps([
        attributes.size, attributes.permissions, attributes.mtime, attributes.uid, attributes.gid,
    ], separators=(",", ":")).encode("ascii")
    return hashlib.sha256(content_digest + metadata).hexdigest()


def _attrs(reader: _Reader) -> _Attrs:
    flags = reader.u32()
    if flags & ~0x8000000F:
        raise SftpError("invalid_response")
    size = reader.u64() if flags & 1 else None
    uid, gid = (reader.u32(), reader.u32()) if flags & 2 else (None, None)
    permissions = reader.u32() if flags & 4 else None
    if flags & 8:
        reader.u32()  # Access time can change when this very request reads a directory.
        mtime = reader.u32()
    else:
        mtime = None
    if flags & 0x80000000:
        count = reader.u32()
        if count > 64:
            raise SftpError("invalid_response")
        for _ in range(count):
            reader.string(256)
            reader.string(16384)
    if size is not None and size > 2**63 - 1:
        raise SftpError("invalid_response")
    if permissions is not None and permissions > 0xFFFF:
        raise SftpError("invalid_response")
    return _Attrs(size, permissions, mtime, uid, gid)


@dataclass
class PageResume:
    root: str
    path: str
    handle: bytes
    seen: set[bytes]
    pending: list[tuple[bytes, _Attrs]]
    fingerprint: tuple[_Attrs, ...]
    probe: int


@dataclass(frozen=True)
class DirectoryPage:
    """One page. `stop` is None when complete, otherwise count, budget, or encoded."""

    entries: list[dict[str, str | int]]
    resume: PageResume | None
    stop: str | None = None


def _listing_bytes(entries: list[dict[str, str | int]]) -> int:
    body = json.dumps({"version": 1, "entries": entries}).encode("ascii")
    return len(b"SSHIFT_LIST_V1\0") + len(body) + 1


def _status(reader: _Reader) -> int:
    code = reader.u32()
    reader.string(STDERR_LIMIT)
    reader.string(256)
    reader.end()
    if code > 8:
        raise SftpError("invalid_response")
    return code


def _remote_error(code: int) -> SftpError:
    if code in {0, 1, 5}:
        return SftpError("invalid_response")
    if code in {6, 7}:
        return SftpError("connection_lost")
    return SftpError({2: "root_unavailable", 3: "root_permission", 8: "remote_unsupported"}
                     .get(code, "ssh_failed"))


def _safe_text(value: str) -> bool:
    return not any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value)


def _management_path(root: str, path: str) -> bytes:
    paths = _directory_paths(root, path)
    if not path or any(len(part.encode("utf-8")) > 255 for part in path.split("/")):
        raise SftpError("invalid_path")
    return paths[-1]


def _directory_paths(root: str, path: str) -> list[bytes]:
    try:
        raw_root, raw_path = root.encode("utf-8"), path.encode("utf-8")
    except (AttributeError, UnicodeError):
        raise SftpError("invalid_path") from None
    root_parts = raw_root[1:].split(b"/") if raw_root != b"/" else []
    path_parts = raw_path.split(b"/") if raw_path else []
    if (not raw_root.startswith(b"/") or len(raw_root) > 1024 or len(raw_path) > 1024
            or not _safe_text(root) or not _safe_text(path)
            or any(part in {b"", b".", b".."} for part in root_parts + path_parts)):
        raise SftpError("invalid_path")
    result, current = [b"/"], b""
    for part in root_parts + path_parts:
        current += b"/" + part
        result.append(current)
    return result


def _mounts(data: bytes) -> MountTable:
    lines = data.splitlines()
    if not lines or len(data) > MOUNTINFO_LIMIT or len(lines) > 4096:
        raise ValueError("Mount metadata limit")
    mounts = []
    for line in lines:
        before, after = line.split(b" - ", 1)
        fields, tail = before.split(), after.split()
        if len(fields) < 6 or len(tail) < 3 or not re.fullmatch(rb"[0-9]+:[0-9]+", fields[2]):
            raise ValueError("Invalid mount metadata")
        path = re.sub(rb"\\([0-7]{3})", lambda match: bytes([int(match[1], 8)]), fields[4])
        if (not path.startswith(b"/") or b"\0" in path
                or (path != b"/" and any(part in {b"", b".", b".."}
                                           for part in path[1:].split(b"/")))
                or not re.fullmatch(rb"[A-Za-z0-9_.-]{1,64}", tail[0])):
            raise ValueError("Invalid mount metadata")
        mounts.append((path, tail[0]))
    return mounts


class SftpSession:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self._process = process
        self._loop = asyncio.get_running_loop()
        self._closed = False
        self._busy = False
        self._fault: str | None = None
        self._next_id = 0
        self._received = 0
        self._receive_limit = LIST_OUTPUT_LIMIT
        self._stderr = bytearray()
        self.extensions: dict[bytes, bytes] = {}
        self._idle = asyncio.Event()
        self._idle.set()
        self._cleanup_task: asyncio.Task[None] | None = None
        self._stderr_task = asyncio.create_task(self._capture_stderr())

    @classmethod
    async def connect(cls, command: list[str], *, pass_fds: tuple[int, ...] = ()) -> SftpSession:
        environment = dict(os.environ, LC_ALL="C", LANG="C", SSH_ASKPASS_REQUIRE="never")
        spawning = asyncio.create_task(asyncio.create_subprocess_exec(
            *command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True, env=environment, limit=65536, pass_fds=pass_fds,
        ))
        try:
            process = await asyncio.shield(spawning)
        except asyncio.CancelledError:
            # The fork may already have happened when the awaiting request is cancelled.
            # Keep ownership of the spawn result and reap that process before returning.
            async def dispose_spawn() -> None:
                try:
                    process = await spawning
                    await cls(process).aclose()
                except OSError:
                    pass

            cleanup = asyncio.create_task(dispose_spawn())
            await asyncio.shield(cleanup)
            raise
        except OSError:
            raise SftpError("ssh_unavailable") from None
        session = cls(process)
        try:
            await session._run(session._hello)
            return session
        except BaseException as error:
            await session.aclose()
            if isinstance(error, SftpError) and error.code == "connection_lost":
                stderr = bytes(session._stderr)
                if b"subsystem request failed" in stderr.lower():
                    raise SftpError("remote_unsupported") from None
                result = CommandResult(process.returncode or 255, b"", stderr)
                raise SftpError(ssh_failure(result).code) from None
            raise

    @property
    def alive(self) -> bool:
        return not self._closed and self._process.returncode is None and self._fault is None

    async def _capture_stderr(self) -> None:
        assert self._process.stderr is not None
        try:
            while chunk := await self._process.stderr.read(4096):
                if len(self._stderr) + len(chunk) > STDERR_LIMIT:
                    self._fault = "output_limit"
                    self.close()
                    return
                self._stderr.extend(chunk)
        except (OSError, asyncio.CancelledError):
            return

    async def _run(self, operation: Callable[[], Awaitable[T]], *,
                   output_limit: int = LIST_OUTPUT_LIMIT, timeout: float | None = None) -> T:
        if self._fault is not None:
            raise SftpError(self._fault)
        if not self.alive:
            self.close()
            raise SftpError("connection_lost")
        if self._busy:
            raise SftpError("busy")
        self._busy = True
        self._idle.clear()
        self._received, self._receive_limit = 0, output_limit
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS if timeout is None else timeout):
                return await operation()
        except TimeoutError:
            self.close()
            raise SftpError("timeout") from None
        except asyncio.CancelledError:
            self.close()
            raise
        except (OSError, asyncio.IncompleteReadError, ConnectionError):
            self.close()
            raise SftpError(self._fault or "connection_lost") from None
        except SftpError as error:
            if error.code in FATAL_ERRORS:
                self.close()
            raise
        finally:
            self._busy = False
            self._idle.set()

    async def _write(self, payload: bytes) -> None:
        if self._closed:
            raise SftpError(self._fault or "connection_lost")
        assert self._process.stdin is not None
        self._process.stdin.write(_u32(len(payload)) + payload)
        await self._process.stdin.drain()

    async def _packet(self) -> tuple[int, _Reader]:
        assert self._process.stdout is not None
        length = struct.unpack(">I", await self._process.stdout.readexactly(4))[0]
        if length < 1:
            raise SftpError("invalid_response")
        if length > PACKET_LIMIT:
            raise SftpError("output_limit")
        self._received += length + 4
        if self._received > self._receive_limit:
            raise SftpError("output_limit")
        data = await self._process.stdout.readexactly(length)
        if self._fault is not None or self._closed:
            raise SftpError(self._fault or "connection_lost")
        return data[0], _Reader(data[1:])

    async def _hello(self) -> None:
        await self._write(b"\x01" + _u32(3))
        kind, reader = await self._packet()
        if kind != 2:
            raise SftpError("invalid_response")
        if reader.u32() != 3:
            raise SftpError("remote_unsupported")
        while reader.offset < len(reader.data):
            name, value = reader.string(256), reader.string(16384)
            if not name or name in self.extensions or len(self.extensions) >= 64:
                raise SftpError("invalid_response")
            self.extensions[name] = value
        reader.end()

    async def _request(self, kind: int, payload: bytes) -> tuple[int, _Reader]:
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                self._next_id = (self._next_id + 1) & 0xFFFFFFFF
                await self._write(bytes([kind]) + _u32(self._next_id) + payload)
                response, reader = await self._packet()
                if reader.u32() != self._next_id:
                    raise SftpError("invalid_response")
                return response, reader
        except TimeoutError:
            self.close()
            raise SftpError("timeout") from None

    async def _lstat(self, path: bytes) -> _Attrs:
        kind, reader = await self._request(7, _string(path))
        if kind == 101:
            raise _remote_error(_status(reader))
        if kind != 105:
            raise SftpError("invalid_response")
        attributes = _attrs(reader)
        reader.end()
        if attributes.permissions is None:
            raise SftpError("invalid_response")
        return attributes

    async def _names(self, kind: int, payload: bytes) -> list[tuple[bytes, _Attrs]]:
        response, reader = await self._request(kind, payload)
        if response == 101:
            code = _status(reader)
            if kind == 12 and code == 1:
                return []
            raise _remote_error(code)
        if response != 104:
            raise SftpError("invalid_response")
        count = reader.u32()
        if not 1 <= count <= ENTRY_LIMIT + 2:
            raise SftpError("invalid_response")
        result = []
        for _ in range(count):
            name = reader.string(2049 if kind == 16 else 255)
            reader.string(16384)  # Human-readable longname is never parsed or displayed.
            result.append((name, _attrs(reader)))
        reader.end()
        return result

    async def _check_directory(self, root: str, path: str) -> list[_Attrs]:
        result = []
        for absolute in _directory_paths(root, path):
            attributes = await self._lstat(absolute)
            assert attributes.permissions is not None
            if stat.S_ISLNK(attributes.permissions):
                raise SftpError("root_symlink")
            if not stat.S_ISDIR(attributes.permissions):
                raise SftpError("root_unavailable")
            names = await self._names(16, _string(absolute))
            if len(names) != 1 or names[0][0] != absolute:
                raise SftpError("root_symlink")
            result.append(attributes)
        return result

    async def _handle(self, kind: int, payload: bytes) -> bytes:
        response, reader = await self._request(kind, payload)
        if response == 101:
            raise _remote_error(_status(reader))
        if response != 102:
            raise SftpError("invalid_response")
        handle = reader.string(256)
        reader.end()
        if not handle:
            raise SftpError("invalid_response")
        return handle

    async def _close_handle(self, handle: bytes) -> None:
        if not self.alive:
            return
        kind, reader = await self._request(4, _string(handle))
        if kind != 101 or _status(reader) != 0:
            raise SftpError("invalid_response")

    def _handle_error(self, error: BaseException) -> None:
        # A cancelled or malformed request can still have its response in flight.
        # Sending CLOSE here would associate that old response with a new request ID.
        if not isinstance(error, SftpError) or error.code in FATAL_ERRORS:
            self.close()

    def _can_read_packet(self, probe: int) -> bool:
        # The closing directory check needs room, or the next packet would kill the session.
        reserve = probe + FINGERPRINT_RESERVE
        return self._received + PACKET_LIMIT + 4 + reserve <= self._receive_limit

    async def _release_page(self, resume: PageResume) -> None:
        handle = resume.handle
        resume.handle = b""
        resume.pending.clear()
        if not handle or not self.alive:
            return
        await self._close_handle(handle)

    async def _confirm_directory(self, resume: PageResume) -> None:
        current = tuple(await self._check_directory(resume.root, resume.path))
        if current != resume.fingerprint:
            raise SftpError("directory_changed")

    async def _finish_page(
        self, resume: PageResume, result: list[dict[str, str | int]],
    ) -> DirectoryPage:
        handle = resume.handle
        resume.handle = b""
        await self._close_handle(handle)
        await self._confirm_directory(resume)
        return DirectoryPage(result, None)

    async def _fill_page(self, resume: PageResume) -> DirectoryPage:
        result: list[dict[str, str | int]] = []
        # Same total as _listing_bytes(result), kept incrementally so a page stays linear.
        encoded = _listing_bytes(result)
        stopped = "count"
        while len(result) < ENTRY_LIMIT:
            if not resume.pending:
                if not self._can_read_packet(resume.probe):
                    if not result:
                        raise SftpError("listing_limit")
                    stopped = "budget"
                    break
                names = await self._names(12, _string(resume.handle))
                if not names:
                    return await self._finish_page(resume, result)
                resume.pending.extend(names)
            name, attributes = resume.pending[0]
            if name in {b".", b".."}:
                resume.pending.pop(0)
                continue
            if not name or b"/" in name or b"\0" in name or name in resume.seen:
                raise SftpError("invalid_response")
            if (attributes.size is None or attributes.permissions is None
                    or attributes.mtime is None):
                raise SftpError("invalid_response")
            mode = attributes.permissions
            kind = ("directory" if stat.S_ISDIR(mode) else
                    "file" if stat.S_ISREG(mode) else
                    "symlink" if stat.S_ISLNK(mode) else "special")
            entry: dict[str, str | int] = {
                "name_hex": name.hex(), "kind": kind, "size": attributes.size,
                "mtime_ns": attributes.mtime * 1_000_000_000,
            }
            grown = encoded + len(json.dumps(entry)) + (2 if result else 0)
            if grown > LIST_OUTPUT_LIMIT:
                if not result:
                    raise SftpError("listing_limit")
                stopped = "encoded"
                break
            resume.pending.pop(0)
            resume.seen.add(name)
            result.append(entry)
            encoded = grown
        if stopped == "count" and not resume.pending:
            if not self._can_read_packet(resume.probe):
                stopped = "budget"
            else:
                names = await self._names(12, _string(resume.handle))
                if not names:
                    return await self._finish_page(resume, result)
                resume.pending.extend(names)
        await self._confirm_directory(resume)
        return DirectoryPage(result, resume, stopped)

    async def _read_page_body(
        self, root: str, path: str, resume: PageResume | None,
    ) -> DirectoryPage:
        try:
            if resume is None:
                started = self._received
                before = await self._check_directory(root, path)
                absolute = _directory_paths(root, path)[-1]
                handle = await self._handle(11, _string(absolute))
                resume = PageResume(
                    root, path, handle, set(), [], tuple(before), self._received - started,
                )
            elif resume.root != root or resume.path != path or not resume.handle:
                raise SftpError("invalid_response")
            return await self._fill_page(resume)
        except BaseException as error:
            self._handle_error(error)
            if resume is not None:
                try:
                    await self._release_page(resume)
                except BaseException as close_error:
                    self._handle_error(close_error)
            raise

    async def list(self, root: str, path: str) -> list[dict[str, str | int]]:
        """Read a whole directory or fail without returning a partial listing."""

        async def listing() -> list[dict[str, str | int]]:
            page = await self._read_page_body(root, path, None)
            if page.resume is None:
                return page.entries
            # A receive-budget stop is fatal for a one-shot read and must not CLOSE.
            if page.stop == "budget":
                raise SftpError("output_limit")
            await self._release_page(page.resume)
            raise SftpError("listing_limit")

        return await self._run(listing)

    async def read_page(
        self, root: str, path: str, resume: PageResume | None,
    ) -> DirectoryPage:
        """Return one bounded page, keeping the directory handle when more names remain."""
        return await self._run(lambda: self._read_page_body(root, path, resume))

    async def release_listing(self, resume: PageResume) -> None:
        await self._run(lambda: self._release_page(resume))

    async def _read_file(self, path: bytes, limit: int) -> bytes:
        handle = await self._handle(3, _string(path) + _u32(1) + _u32(0))
        data = bytearray()
        try:
            while True:
                length = min(32768, limit + 1 - len(data))
                kind, reader = await self._request(
                    5, _string(handle) + struct.pack(">Q", len(data)) + _u32(length),
                )
                if kind == 101:
                    code = _status(reader)
                    if code == 1:
                        return bytes(data)
                    raise _remote_error(code)
                if kind != 103:
                    raise SftpError("invalid_response")
                chunk = reader.string(length)
                reader.end()
                if not chunk:
                    raise SftpError("invalid_response")
                data.extend(chunk)
                if len(data) > limit:
                    raise SftpError("storage_unavailable")
        except BaseException as error:
            self._handle_error(error)
            raise
        finally:
            await self._close_handle(handle)

    async def read_file(self, path: str, limit: int) -> bytes:
        """Bounded metadata read; application callers use /proc/self/mountinfo only."""
        if (type(limit) is not int or not 0 < limit <= MOUNTINFO_LIMIT
                or not isinstance(path, str) or not path.startswith("/")
                or not _safe_text(path)):
            raise SftpError("invalid_path")
        return await self._run(lambda: self._read_file(path.encode("utf-8"), limit))

    async def _management_request(self, kind: int, payload: bytes) -> tuple[int, _Reader]:
        return await self._request(kind, payload)

    @staticmethod
    def _management_error(code: int) -> SftpError:
        if code in {0, 1, 5, 6, 7}:
            return _remote_error(code)
        return SftpError({2: "file_missing", 3: "root_permission", 8: "remote_unsupported"}
                         .get(code, "operation_failed"))

    async def _management_status(self, kind: int, payload: bytes) -> None:
        response, reader = await self._management_request(kind, payload)
        if response != 101:
            raise SftpError("invalid_response")
        code = _status(reader)
        if code:
            raise self._management_error(code)

    async def _creation_status(self, root: str, path: str, kind: int, payload: bytes) -> None:
        """Classify a synchronized FAILURE without retrying the creation."""
        response, reader = await self._management_request(kind, payload)
        if response != 101:
            raise SftpError("invalid_response")
        code = _status(reader)
        if code == 4 and self.alive:
            try:
                await self._new_target(root, path)
            except SftpError as error:
                if error.code == "target_exists":
                    raise
                # An inconclusive boundary/protocol probe cannot authorize cleanup.
                self.close()
            except (OSError, asyncio.IncompleteReadError, ConnectionError):
                self.close()
        if code:
            raise self._management_error(code)

    async def _management_handle(self, payload: bytes) -> bytes:
        response, reader = await self._management_request(3, payload)
        if response == 101:
            raise self._management_error(_status(reader))
        if response != 102:
            raise SftpError("invalid_response")
        handle = reader.string(256)
        reader.end()
        if not handle:
            raise SftpError("invalid_response")
        return handle

    async def _management_stat(self, path: bytes, *, missing_ok: bool = False,
                               require_permissions: bool = True) -> _Attrs | None:
        response, reader = await self._management_request(7, _string(path))
        if response == 101:
            code = _status(reader)
            if code == 2 and missing_ok:
                return None
            raise self._management_error(code)
        if response != 105:
            raise SftpError("invalid_response")
        attributes = _attrs(reader)
        reader.end()
        if require_permissions and attributes.permissions is None:
            raise SftpError("invalid_response")
        return attributes

    async def _fstat(self, handle: bytes) -> _Attrs:
        response, reader = await self._management_request(8, _string(handle))
        if response == 101:
            raise self._management_error(_status(reader))
        if response != 105:
            raise SftpError("invalid_response")
        attributes = _attrs(reader)
        reader.end()
        if attributes.permissions is None or attributes.size is None or attributes.mtime is None:
            raise SftpError("invalid_response")
        return attributes

    async def _managed_target(self, root: str, path: str, *, missing_ok: bool = False) -> tuple[bytes, _Attrs | None]:
        absolute = _management_path(root, path)
        await self._check_directory(root, path.rpartition("/")[0])
        attributes = await self._management_stat(absolute, missing_ok=missing_ok)
        if attributes is not None:
            mode = attributes.permissions
            assert mode is not None
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise SftpError("file_type")
            names = await self._names(16, _string(absolute))
            if len(names) != 1 or names[0][0] != absolute:
                raise SftpError("root_symlink")
        return absolute, attributes

    async def _new_target(self, root: str, path: str) -> bytes:
        """Treat every existing destination as a collision without following it."""
        absolute = _management_path(root, path)
        await self._check_directory(root, path.rpartition("/")[0])
        if await self._management_stat(absolute, missing_ok=True, require_permissions=False) is not None:
            raise SftpError("target_exists")
        return absolute

    async def management_kind(self, root: str, path: str) -> str:
        """Inspect a safe management target without changing the remote filesystem."""
        _directory_paths(root, path)

        async def inspecting() -> str:
            if not path:
                await self._check_directory(root, path)
                return "directory"
            _, attributes = await self._managed_target(root, path)
            assert attributes is not None
            return "directory" if stat.S_ISDIR(attributes.permissions or 0) else "file"

        return await self._run(inspecting)

    async def open_download(self, root: str, path: str) -> SftpDownload:
        """Validate and acquire a streaming handle before the HTTP response starts."""
        _management_path(root, path)
        if self._fault is not None:
            raise SftpError(self._fault)
        if not self.alive:
            raise SftpError("connection_lost")
        if self._busy:
            raise SftpError("busy")
        self._busy = True
        self._idle.clear()
        self._received, self._receive_limit = 0, TRANSFER_LIMIT + MANAGEMENT_OUTPUT_LIMIT
        handle = b""
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                absolute, before = await self._managed_target(root, path)
                assert before is not None and before.permissions is not None
                if not stat.S_ISREG(before.permissions):
                    raise SftpError("file_type")
                if before.size is None or before.mtime is None:
                    raise SftpError("invalid_response")
                if before.size > TRANSFER_LIMIT:
                    raise SftpError("transfer_limit")
                handle = await self._management_handle(_string(absolute) + _u32(1) + _u32(0))
                opened = await self._fstat(handle)
                if opened != before:
                    raise SftpError("file_changed")
                stream = SftpDownload(self, root, path, handle, before)
                handle = b""  # The lease now owns this handle and its cleanup.
                if stream.size == 0:
                    await stream.read()  # Verify an empty response before Content-Length: 0.
                return stream
        except BaseException as error:
            if isinstance(error, TimeoutError):
                self.close()
                error = SftpError("timeout")
            elif isinstance(error, (OSError, asyncio.IncompleteReadError, ConnectionError)):
                self.close()
                error = SftpError(self._fault or "connection_lost")
            self._handle_error(error)
            try:
                if handle:
                    await self._close_handle(handle)
            except BaseException as cleanup_error:
                self._handle_error(cleanup_error)
                if isinstance(cleanup_error, (OSError, asyncio.IncompleteReadError, ConnectionError)):
                    raise SftpError(self._fault or "connection_lost") from None
                raise
            finally:
                self._busy = False
                self._idle.set()
            raise error

    async def download(self, root: str, path: str) -> SftpDownload:
        return await self.open_download(root, path)

    async def _text_snapshot(self, root: str, path: str,
                             verify: Callable[[], None] | None = None) -> tuple[bytes, _Attrs]:
        """Read a bounded regular file while the caller owns the channel lease."""
        handle = b""
        try:
            if verify:
                verify()
            absolute, before = await self._managed_target(root, path)
            assert before is not None
            if not stat.S_ISREG(before.permissions or 0):
                raise SftpError("file_type")
            if before.size is None or before.mtime is None:
                raise SftpError("invalid_response")
            if before.size > TEXT_LIMIT:
                raise SftpError("text_limit")
            handle = await self._management_handle(_string(absolute) + _u32(1) + _u32(0))
            if await self._fstat(handle) != before:
                raise SftpError("file_changed")
            content = bytearray()
            while True:
                if verify:
                    verify()
                length = min(TRANSFER_CHUNK, before.size - len(content) + 1)
                kind, reader = await self._management_request(
                    5, _string(handle) + struct.pack(">Q", len(content)) + _u32(length),
                )
                if kind == 101:
                    code = _status(reader)
                    if code != 1:
                        raise self._management_error(code)
                    if len(content) != before.size:
                        raise SftpError("file_changed")
                    break
                if kind != 103:
                    raise SftpError("invalid_response")
                chunk = reader.string(length)
                reader.end()
                if not chunk:
                    raise SftpError("invalid_response")
                content.extend(chunk)
                if len(content) > before.size:
                    raise SftpError("file_changed")
            opened = await self._fstat(handle)
            _, located = await self._managed_target(root, path)
            if opened != before or located != before:
                raise SftpError("file_changed")
            if verify:
                verify()
            return bytes(content), before
        except BaseException as error:
            self._handle_error(error)
            raise
        finally:
            if handle and self.alive:
                await self._close_handle(handle)

    async def read_text(self, root: str, path: str, *,
                        verify: Callable[[], None] | None = None) -> tuple[bytes, str]:
        _management_path(root, path)

        async def reading() -> tuple[bytes, str]:
            content, attributes = await self._text_snapshot(root, path, verify)
            return content, _text_revision(hashlib.sha256(content).digest(), attributes)

        return await self._run(reading, output_limit=MANAGEMENT_OUTPUT_LIMIT,
                               timeout=TRANSFER_TIMEOUT)

    async def _check_text_revision(self, root: str, path: str, revision: str,
                                   original: _Attrs,
                                   verify: Callable[[], None] | None) -> None:
        try:
            content, attributes = await self._text_snapshot(root, path, verify)
        except SftpError as error:
            if error.code == "file_missing":
                raise SftpError("file_changed") from None
            raise
        if (attributes != original
                or _text_revision(hashlib.sha256(content).digest(), attributes) != revision):
            raise SftpError("file_changed")

    async def save_text(self, root: str, path: str, content: bytes, revision: str, *,
                        before_publish: Callable[[], None] | None = None) -> dict[str, str | int]:
        if (not isinstance(content, bytes) or not isinstance(revision, str)
                or not re.fullmatch(r"[0-9a-f]{64}", revision)):
            raise SftpError("invalid_path")
        if len(content) > TEXT_LIMIT:
            raise SftpError("text_limit")

        async def chunks():
            yield content

        return await self.upload(root, path, chunks(), overwrite=True,
                                 before_publish=before_publish, expected_revision=revision)

    async def upload(self, root: str, path: str, chunks: AsyncIterable[bytes], *, overwrite: bool = False,
                     before_publish: Callable[[], None] | None = None,
                     expected_revision: str | None = None) -> dict[str, str | int]:
        _management_path(root, path)
        if type(overwrite) is not bool:
            raise SftpError("invalid_path")
        if expected_revision is not None and (not overwrite or not isinstance(expected_revision, str)
                                               or not re.fullmatch(r"[0-9a-f]{64}", expected_revision)):
            raise SftpError("invalid_path")

        async def writing() -> dict[str, str | int]:
            original = None
            if overwrite:
                destination, original = await self._managed_target(root, path, missing_ok=True)
                if expected_revision is not None and original is None:
                    raise SftpError("file_changed")
                if original is not None:
                    if not stat.S_ISREG(original.permissions or 0):
                        raise SftpError("file_type")
                    if original.size is None or original.mtime is None:
                        raise SftpError("invalid_response")
                    if self.extensions.get(b"posix-rename@openssh.com") != b"1":
                        raise SftpError("overwrite_unsupported")
                    if expected_revision is not None:
                        await self._check_text_revision(root, path, expected_revision,
                                                        original, before_publish)
            else:
                destination = await self._new_target(root, path)
            parent = path.rpartition("/")[0]
            temporary = f"{parent}/" if parent else ""
            temporary += f".sshift-upload-{secrets.token_hex(16)}"
            absolute = _management_path(root, temporary)
            handle = b""
            created = False
            published = False
            size = 0
            content_digest = hashlib.sha256()
            try:
                handle = await self._management_handle(_string(absolute) + _u32(2 | 8 | 32) + _u32(4) + _u32(0o600))
                created = True
                pending = bytearray()
                iterator = aiter(chunks)
                while True:
                    try:
                        async with asyncio.timeout(TIMEOUT_SECONDS):
                            chunk = await anext(iterator)
                    except StopAsyncIteration:
                        break
                    except TimeoutError:
                        self.close()
                        raise SftpError("timeout") from None
                    if not isinstance(chunk, bytes):
                        raise SftpError("invalid_path")
                    if size + len(pending) + len(chunk) > TRANSFER_LIMIT:
                        raise SftpError("transfer_limit")
                    if expected_revision is not None:
                        if size + len(pending) + len(chunk) > TEXT_LIMIT:
                            raise SftpError("text_limit")
                        content_digest.update(chunk)
                    pending.extend(chunk)
                    while len(pending) >= TRANSFER_CHUNK:
                        body = bytes(pending[:TRANSFER_CHUNK])
                        del pending[:TRANSFER_CHUNK]
                        await self._management_status(6, _string(handle) + struct.pack(">Q", size) + _string(body))
                        size += len(body)
                if pending:
                    await self._management_status(6, _string(handle) + struct.pack(">Q", size) + _string(bytes(pending)))
                    size += len(pending)
                if original is not None:
                    # Keep incomplete content private, then restore the destination mode
                    # through the owned handle before atomically publishing the result.
                    await self._management_status(
                        10, _string(handle) + _u32(4) + _u32(stat.S_IMODE(original.permissions or 0)),
                    )
                written = await self._fstat(handle)
                if written.size != size or not stat.S_ISREG(written.permissions or 0):
                    raise SftpError("file_changed")
                if (original is not None and stat.S_IMODE(written.permissions or 0)
                        != stat.S_IMODE(original.permissions or 0)):
                    raise SftpError("file_changed")
                if self.extensions.get(b"fsync@openssh.com") == b"1":
                    await self._management_status(200, _string(b"fsync@openssh.com") + _string(handle))
                await self._close_handle(handle)
                handle = b""
                if original is None:
                    destination = await self._new_target(root, path)
                _, complete = await self._managed_target(root, temporary)
                if complete != written:
                    raise SftpError("file_changed")
                if original is not None:
                    destination, current = await self._managed_target(root, path, missing_ok=True)
                    if current != original:
                        raise SftpError("file_changed")
                    if expected_revision is not None:
                        await self._check_text_revision(root, path, expected_revision,
                                                        original, before_publish)
                if before_publish is not None:
                    before_publish()
                if original is not None:
                    try:
                        await self._management_status(
                            200, _string(b"posix-rename@openssh.com") + _string(absolute) + _string(destination),
                        )
                    except SftpError as error:
                        if error.code == "remote_unsupported":
                            raise SftpError("overwrite_unsupported") from error
                        raise
                else:
                    await self._creation_status(root, path, 18, _string(absolute) + _string(destination))
                published = True
                result: dict[str, str | int] = {"path": path, "size": size}
                if expected_revision is not None:
                    result["revision"] = _text_revision(content_digest.digest(), written)
                return result
            except BaseException as error:
                self._handle_error(error)
                raise
            finally:
                if handle and self.alive:
                    await self._close_handle(handle)
                if created and not published and self.alive:
                    try:
                        await self._management_status(13, _string(absolute))
                    except SftpError:
                        # A final-name collision must never remove that final name.
                        pass

        return await self._run(writing, output_limit=MANAGEMENT_OUTPUT_LIMIT, timeout=TRANSFER_TIMEOUT)

    async def mkdir(self, root: str, path: str) -> None:
        _management_path(root, path)

        async def creating() -> None:
            absolute = await self._new_target(root, path)
            await self._creation_status(root, path, 14, _string(absolute) + _u32(4) + _u32(0o700))
            await self._check_directory(root, path)

        await self._run(creating)

    async def move(self, root: str, source: str, destination: str, *,
                   authorize_source: Callable[[str], None] | None = None) -> None:
        _management_path(root, source)
        _management_path(root, destination)
        if source == destination or destination.startswith(source + "/"):
            raise SftpError("invalid_path")

        async def moving() -> None:
            old, before = await self._managed_target(root, source)
            assert before is not None
            source_kind = "directory" if stat.S_ISDIR(before.permissions or 0) else "file"
            if authorize_source is not None:
                authorize_source(source_kind)
            new, existing = await self._managed_target(root, destination, missing_ok=True)
            if existing is not None:
                raise SftpError("target_exists")
            old, current = await self._managed_target(root, source)
            if current != before:
                raise SftpError("file_changed")
            if authorize_source is not None:
                authorize_source(source_kind)
            await self._management_status(18, _string(old) + _string(new))

        await self._run(moving)

    async def rename(self, root: str, source: str, destination: str) -> None:
        await self.move(root, source, destination)

    async def remove(self, root: str, path: str, recursive: bool = False, *,
                     authorize_directory: Callable[[str], None] | None = None) -> None:
        _management_path(root, path)
        if type(recursive) is not bool:
            raise SftpError("invalid_path")

        async def removing() -> None:
            plan: list[tuple[str, _Attrs]] = []

            async def inspect(relative: str, depth: int) -> None:
                if depth > DELETE_DEPTH_LIMIT or len(plan) >= DELETE_ENTRY_LIMIT:
                    raise SftpError("delete_limit")
                _, attributes = await self._managed_target(root, relative)
                assert attributes is not None
                if stat.S_ISDIR(attributes.permissions or 0):
                    if authorize_directory is not None:
                        authorize_directory(relative)
                    page = await self._read_page_body(root, relative, None)
                    while True:
                        if page.entries and not recursive:
                            if page.resume is not None:
                                await self._release_page(page.resume)
                            raise SftpError("directory_not_empty")
                        try:
                            for entry in page.entries:
                                raw = bytes.fromhex(str(entry["name_hex"]))
                                try:
                                    name = raw.decode("utf-8")
                                except UnicodeDecodeError:
                                    raise SftpError("file_type") from None
                                await inspect(relative + "/" + name, depth + 1)
                        except BaseException:
                            if page.resume is not None:
                                await self._release_page(page.resume)
                            raise
                        if page.resume is None:
                            break
                        page = await self._read_page_body(root, relative, page.resume)
                if len(plan) >= DELETE_ENTRY_LIMIT:
                    raise SftpError("delete_limit")
                plan.append((relative, attributes))

            await inspect(path, 0)
            completed = 0
            try:
                for relative, before in plan:
                    absolute, current = await self._managed_target(root, relative)
                    assert current is not None
                    directory = stat.S_ISDIR(before.permissions or 0)
                    # Our child deletions intentionally change directory size/mtime.
                    if ((directory and (current.permissions, current.uid, current.gid) !=
                         (before.permissions, before.uid, before.gid)) or
                            (not directory and current != before)):
                        raise SftpError("file_changed")
                    if authorize_directory is not None:
                        authorize_directory(relative if directory else relative.rpartition("/")[0])
                    await self._management_status(15 if directory else 13, _string(absolute))
                    completed += 1
            except SftpError as error:
                if completed and error.code not in FATAL_ERRORS and self.alive:
                    raise SftpError("delete_partial") from error
                raise

        await self._run(removing, output_limit=MANAGEMENT_OUTPUT_LIMIT, timeout=TRANSFER_TIMEOUT)

    async def _capacity(self, path: bytes, relative: str, filesystem: str) -> tuple[Storage, int]:
        kind, reader = await self._request(200, _string(b"statvfs@openssh.com") + _string(path))
        if kind == 101:
            code = _status(reader)
            if code in {0, 1, 5, 6, 7}:
                raise _remote_error(code)
            raise SftpError("storage_unavailable")
        if kind != 201:
            raise SftpError("invalid_response")
        values = [reader.u64() for _ in range(11)]
        reader.end()
        block_size, fragment, blocks, free, available = values[:5]
        unit = fragment or block_size
        total = blocks * unit
        if not unit or not 0 < total <= 2**63 - 1 or not 0 <= available <= free <= blocks:
            raise SftpError("storage_unavailable")
        return ({"path": relative, "filesystem": filesystem, "status": "ok",
                 "total": total, "used": (blocks - free) * unit,
                 "available": available * unit}, values[8])

    async def storage(self, root: str) -> tuple[StorageList, bool]:
        async def storage() -> tuple[StorageList, bool]:
            if self.extensions.get(b"statvfs@openssh.com") != b"2":
                raise SftpError("storage_unavailable")
            before = await self._check_directory(root, "")
            raw_root = root.encode("utf-8")
            mounts: MountTable = []
            partial = False
            try:
                mounts = _mounts(await self._read_file(b"/proc/self/mountinfo", MOUNTINFO_LIMIT))
            except ValueError:
                partial = True
            except SftpError as error:
                if error.code in FATAL_ERRORS:
                    raise
                partial = True
            covering = [(path, filesystem) for path, filesystem in mounts
                        if path == raw_root or raw_root.startswith(path.rstrip(b"/") + b"/")]
            filesystem = (max(covering, key=lambda item: len(item[0]))[1].decode("ascii")
                          if covering else "")
            unavailable: Storage = {"path": "", "filesystem": filesystem,
                                    "status": "unavailable", "total": None,
                                    "used": None, "available": None}
            seen: set[int] = set()
            try:
                item, fsid = await self._capacity(raw_root, "", filesystem)
                items = [item]
                if fsid:
                    seen.add(fsid)
            except SftpError as error:
                if error.code != "storage_unavailable":
                    raise
                items, partial = [unavailable], True
            prefix = raw_root.rstrip(b"/") + b"/"
            paths_seen: set[bytes] = {raw_root}
            for absolute, kind in sorted(mounts):
                if (kind in VIRTUAL_FILESYSTEMS or absolute in paths_seen
                        or not absolute.startswith(prefix)):
                    continue
                paths_seen.add(absolute)
                raw_relative = absolute[len(prefix):]
                try:
                    relative = raw_relative.decode("utf-8")
                    if len(raw_relative) > 1024 or not _safe_text(relative):
                        raise ValueError("Unsafe mount path")
                    mount_before = await self._check_directory(root, relative)
                    try:
                        item, fsid = await self._capacity(absolute, relative, kind.decode("ascii"))
                    except SftpError as error:
                        if error.code != "storage_unavailable":
                            raise
                        item = {"path": relative, "filesystem": kind.decode("ascii"),
                                "status": "unavailable", "total": None, "used": None,
                                "available": None}
                        fsid, partial = 0, True
                    if mount_before != await self._check_directory(root, relative):
                        partial = True
                        continue
                    if fsid and fsid in seen:
                        continue
                    if len(items) >= STORAGE_LIMIT:
                        partial = True
                        break
                    if fsid:
                        seen.add(fsid)
                    items.append(item)
                except (UnicodeError, ValueError):
                    partial = True
                except SftpError as error:
                    if error.code in FATAL_ERRORS:
                        raise
                    if error.code not in {"root_symlink", "root_unavailable"}:
                        partial = True
            if before != await self._check_directory(root, ""):
                raise SftpError("directory_changed")
            return items, partial

        return await self._run(storage, output_limit=8 * 1024 * 1024)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                os.killpg(self._process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._schedule_reap)

    def _schedule_reap(self) -> None:
        if self._process.stdin is not None:
            self._process.stdin.close()
        if self._cleanup_task is None:
            self._cleanup_task = self._loop.create_task(self._reap())

    async def _reap(self) -> None:
        await self._idle.wait()
        if self._process.stdout is not None:
            try:
                while await self._process.stdout.read(65536):
                    pass
            except (OSError, asyncio.IncompleteReadError):
                pass
        await self._process.wait()
        await asyncio.gather(self._stderr_task, return_exceptions=True)

    async def aclose(self) -> None:
        self.close()
        self._schedule_reap()
        if self._cleanup_task is not None:
            await asyncio.shield(self._cleanup_task)


class SftpDownload:
    """One regular-file handle and its channel lease, released on every exit."""

    def __init__(self, session: SftpSession, root: str, path: str,
                 handle: bytes, attributes: _Attrs) -> None:
        assert attributes.size is not None
        self.size = attributes.size
        self._session, self._root, self._path = session, root, path
        self._handle, self._before = handle, attributes
        self._offset = 0
        self._closed = False
        self._error: SftpError | None = None
        self._lock = asyncio.Lock()
        self._started = self._activity = asyncio.get_running_loop().time()
        self._watchdog = asyncio.create_task(self._watch())

    def __aiter__(self) -> SftpDownload:
        return self

    async def __anext__(self) -> bytes:
        chunk = await self.read()
        if not chunk:
            raise StopAsyncIteration
        return chunk

    async def _watch(self) -> None:
        try:
            while not self._closed:
                now = asyncio.get_running_loop().time()
                delay = min(self._started + TRANSFER_TIMEOUT, self._activity + TIMEOUT_SECONDS) - now
                if delay <= 0:
                    self._error = SftpError("timeout")
                    self._session.close()
                    async with self._lock:
                        await self._finish()
                    return
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return

    async def _finish(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            handle, self._handle = self._handle, b""
            if handle:
                await self._session._close_handle(handle)
        except BaseException as error:
            self._session._handle_error(error)
            raise
        finally:
            if self._watchdog is not asyncio.current_task():
                self._watchdog.cancel()
            self._session._busy = False
            self._session._idle.set()

    async def _confirm_end(self) -> None:
        kind, reader = await self._session._management_request(
            5, _string(self._handle) + struct.pack(">Q", self._offset) + _u32(1),
        )
        if kind == 103:
            reader.string(1)
            reader.end()
            raise SftpError("file_changed")
        if kind != 101:
            raise SftpError("invalid_response")
        code = _status(reader)
        if code != 1:
            raise self._session._management_error(code)
        await self._confirm_metadata()

    async def _confirm_metadata(self) -> None:
        after = await self._session._fstat(self._handle)
        _, located = await self._session._managed_target(self._root, self._path)
        if after != self._before or located != self._before:
            raise SftpError("file_changed")

    async def read(self) -> bytes:
        async with self._lock:
            if self._error is not None:
                raise self._error
            if self._closed:
                return b""
            self._activity = asyncio.get_running_loop().time()
            try:
                length = min(TRANSFER_CHUNK, self.size - self._offset + 1)
                kind, reader = await self._session._management_request(
                    5, _string(self._handle) + struct.pack(">Q", self._offset) + _u32(length),
                )
                if kind == 101:
                    code = _status(reader)
                    if code != 1:
                        raise self._session._management_error(code)
                    if self._offset != self.size:
                        raise SftpError("file_changed")
                    await self._confirm_metadata()
                    await self._finish()
                    return b""
                if kind != 103:
                    raise SftpError("invalid_response")
                chunk = reader.string(length)
                reader.end()
                if not chunk:
                    raise SftpError("invalid_response")
                self._offset += len(chunk)
                if self._offset > self.size:
                    raise SftpError("file_changed")
                if self._offset == self.size:
                    # Keep the final bytes until EOF and metadata checks pass.
                    await self._confirm_end()
                    await self._finish()
                self._activity = asyncio.get_running_loop().time()
                return chunk
            except BaseException as error:
                if isinstance(error, (OSError, asyncio.IncompleteReadError, ConnectionError)):
                    self._session.close()
                    error = SftpError(self._session._fault or "connection_lost")
                self._session._handle_error(error)
                await self._finish()
                if self._error is not None:
                    raise self._error from error
                raise error

    async def aclose(self) -> None:
        if self._lock.locked():
            # Abort the channel rather than interleaving CLOSE with an in-flight READ.
            self._session.close()
        async with self._lock:
            await self._finish()
