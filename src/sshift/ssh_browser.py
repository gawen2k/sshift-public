"""Bounded, memory-only browsing contexts and validated SSH directory listings."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import threading
import time
import unicodedata
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import NotRequired, Protocol, TypedDict

from sshift import management, text_editor
from sshift.folder_permissions import MemoryPermissions, Permissions
from sshift.host_metrics import default_metrics_runner, interpret_metrics, metrics_command
from sshift.sftp import PageResume, SftpError, SftpSession
from sshift.ssh_diagnostics import (
    TIMEOUT_SECONDS,
    CommandRunner,
    ConnectionRequest,
    DiagnosticError,
    ssh_command,
)
from sshift.ssh_storage import StorageSnapshot

LIST_OUTPUT_LIMIT = 2 * 1024 * 1024
ENTRY_LIMIT = 2000
# A directories-only request may skip this many raw names before answering with a cursor.
DIRECTORY_SCAN_LIMIT = 10 * ENTRY_LIMIT
# Answer well before the browser's 25-second request limit even on a slow server.
DIRECTORY_SCAN_SECONDS = 5.0
_scan_clock = time.monotonic
CONTEXT_LIMIT = 32
CONTEXT_TTL = 600
KST = timezone(timedelta(hours=9))
BROWSER_ERRORS = {
    "management_blocked": (403, management.BLOCKED_MESSAGE),
    "storage_unavailable": (422, "스토리지 용량을 확인할 수 없습니다. 파일 탐색은 계속 사용할 수 있습니다."),
    "invalid_path": (400, "폴더 경로를 다시 선택하세요. 상위 경로나 절대 경로는 허용하지 않습니다."),
    "context_expired": (410, "탐색 정보가 만료되었습니다. 대상과 원격 폴더를 다시 확인하세요."),
    "context_limit": (409, "탐색 정보가 너무 많습니다. 열린 탐색을 닫거나 잠시 후 다시 시도하세요."),
    "remote_unsupported": (422, "파일 탐색에는 대상 SSH 서버의 SFTP 기능이 필요합니다."),
    "connection_lost": (410, "서버 연결이 끊겼습니다. 파일 탐색을 다시 열어 연결하세요."),
    "directory_changed": (409, "조회 중 폴더 내용이 변경되었습니다. 새로고침하세요."),
    "listing_cursor": (409, "이어서 받을 목록이 없습니다. 폴더를 다시 여세요."),
    "listing_limit": (422, "폴더 목록이 2,000개 또는 2 MiB 제한을 초과했습니다. 더 작은 폴더를 지정하세요."),
    "busy": (409, "다른 SSH 요청을 처리 중입니다. 완료 후 다시 시도하세요."),
    "timeout": (504, "SSH 요청 시간이 초과되었습니다. 네트워크와 SSH 설정을 확인하세요."),
    "output_limit": (502, "SSH 응답이 제한을 초과했습니다. 폴더 크기와 로그인 출력을 확인하세요."),
    "operation_failed": (422, "파일 작업을 완료하지 못했습니다. 새로고침하고 다시 확인하세요."),
    "target_exists": (409, "같은 이름의 대상이 있습니다. 다른 이름을 사용하세요."),
    "file_missing": (404, "대상이 없습니다. 새로고침하고 다시 확인하세요."),
    "file_type": (422, "일반 파일과 폴더만 지원합니다. 링크와 특수 파일은 사용할 수 없습니다."),
    "transfer_limit": (413, "파일 전송은 64 MiB까지 지원합니다."),
    "archive_limit": (422, "폴더 다운로드는 2,000개 항목과 깊이 16까지 지원합니다. 더 작은 폴더를 선택하세요."),
    "archive_entry": (422, "폴더에 링크, 특수 파일 또는 안전하지 않은 이름이 있어 다운로드할 수 없습니다."),
    "delete_limit": (422, "폴더 삭제 범위를 초과했습니다. 더 작은 폴더를 선택하세요."),
    "directory_not_empty": (409, "비어 있지 않은 폴더입니다. 하위 항목을 다시 확인하세요."),
    "file_changed": (409, "작업 중 대상이 변경되었습니다. 새로고침하고 다시 확인하세요."),
    "delete_partial": (409, "일부 항목을 삭제했지만 작업을 완료하지 못했습니다. 새로고침하세요."),
    "overwrite_unsupported": (422, "이 서버는 안전한 기존 파일 갱신을 지원하지 않습니다."),
    "text_limit": (413, "텍스트 편집은 1 MiB까지 지원합니다."),
}


class BrowserError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        self.status, self.message = BROWSER_ERRORS[code]
        super().__init__(self.message)


class Entry(TypedDict):
    name: str
    kind: str
    size: int
    modified: str
    mtime_ms: int
    path: str | None
    operation_path: str | None
    editable: NotRequired[bool]


class Listing(TypedDict):
    context: str
    root: str
    path: str
    parent: str | None
    entries: list[Entry]
    editable: NotRequired[bool]
    editable_paths: NotRequired[list[str]]
    more: NotRequired[bool]
    cursor: NotRequired[str]


@dataclass(frozen=True)
class BrowseRequest:
    context: str
    path: str
    cursor: str | None = None
    directories: bool = False

    @classmethod
    def parse(cls, data: object) -> BrowseRequest:
        if not isinstance(data, dict):
            raise ValueError("Invalid browse request")
        fields = set(data)
        directories = False
        if "directories" in fields:
            # Only the folder tree asks for subfolders; the flag is never false on the wire.
            if data["directories"] is not True:
                raise ValueError("Invalid browse request")
            directories = True
            fields.discard("directories")
        if fields == {"context", "path"}:
            cursor = None
        elif fields == {"context", "path", "cursor"}:
            cursor = data["cursor"]
            if not isinstance(cursor, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}", cursor):
                raise ValueError("Invalid browse request")
        else:
            raise ValueError("Invalid browse request")
        context = parse_context(data["context"])
        path = data["path"]
        if (
            not isinstance(path, str)
            or len(path.encode("utf-8", "surrogatepass")) > 1024
            or unsafe_text(path)
            or (path and any(part in {"", ".", ".."} for part in path.split("/")))
        ):
            raise BrowserError("invalid_path")
        return cls(context, path, cursor, directories)


def parse_context(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}", value):
        raise BrowserError("context_expired")
    return value


def unsafe_text(value: str) -> bool:
    return any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value)


@dataclass(frozen=True)
class PermissionRequest:
    context: str
    path: str
    enabled: bool
    confirmation: str

    @classmethod
    def parse(cls, data: object) -> PermissionRequest:
        if (not isinstance(data, dict)
                or set(data) != {"context", "path", "enabled", "confirmation"}
                or type(data["enabled"]) is not bool
                or not isinstance(data["confirmation"], str)):
            raise ValueError("Invalid permission request")
        browse = BrowseRequest.parse({"context": data["context"], "path": data["path"]})
        if data["enabled"]:
            if data["confirmation"] not in {"편집 권한 추가", "Enable edit permission"}:
                raise management.ManagementError(
                    "permission_confirmation",
                    "Enter the confirmation phrase exactly ('Enable edit permission' or '편집 권한 추가').",
                    400,
                )
        elif data["confirmation"] != "":
            raise management.ManagementError("permission_confirmation", "Invalid confirmation value.", 400)
        return cls(browse.context, browse.path, data["enabled"], data["confirmation"])


@dataclass(frozen=True)
class OperationRequest:
    operation: str
    context: str
    path: str
    destination: str | None = None
    recursive: bool = False
    size: int | None = None
    overwrite: bool = False

    @classmethod
    def parse(cls, operation: str, data: object) -> OperationRequest:
        shapes = {
            "download": {"context", "path"},
            "download-folder": {"context", "path"},
            "mkdir": {"context", "path", "name"},
            "upload": {"context", "path", "name", "size"},
            "delete": {"context", "path", "recursive", "confirmed"},
            "move": {"context", "path", "destination"},
            "rename": {"context", "path", "name"},
        }
        if (operation not in shapes or not isinstance(data, dict)
                or (set(data) != shapes[operation]
                    and not (operation == "upload" and set(data) == shapes[operation] | {"overwrite"}))):
            raise ValueError("Invalid operation request")
        browse = BrowseRequest.parse({"context": data["context"], "path": data["path"]})
        if operation not in {"mkdir", "upload", "download-folder"} and not browse.path:
            raise BrowserError("invalid_path")
        destination = None
        if operation in {"mkdir", "upload", "rename"}:
            name = data["name"]
            if (not isinstance(name, str) or not name or name in {".", ".."} or "/" in name
                    or unsafe_text(name) or len(name.encode()) > 255):
                raise BrowserError("invalid_path")
            parent = browse.path.rpartition("/")[0] if operation == "rename" else browse.path
            destination = f"{parent}/{name}" if parent else name
        elif operation == "move":
            if not isinstance(data["destination"], str):
                raise BrowserError("invalid_path")
            destination = data["destination"]
        if destination is not None:
            parsed = BrowseRequest.parse({"context": browse.context, "path": destination})
            destination = parsed.path
            if not destination or destination == browse.path or destination.startswith(browse.path + "/") and operation == "move":
                raise BrowserError("invalid_path")
        if operation == "delete" and (data["confirmed"] is not True or type(data["recursive"]) is not bool):
            raise ValueError("Deletion confirmation required")
        size = data.get("size")
        if operation == "upload" and (type(size) is not int or not 0 <= size <= management.TRANSFER_LIMIT):
            raise BrowserError("transfer_limit")
        overwrite = data.get("overwrite", False)
        if type(overwrite) is not bool:
            raise ValueError("Invalid overwrite flag")
        return cls(operation, browse.context, browse.path, destination,
                   data.get("recursive", False), size, overwrite)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


def parse_listing(output: bytes, path: str) -> list[Entry]:
    """Treat filenames and metadata from the remote peer as untrusted data."""
    try:
        if (
            len(output) > LIST_OUTPUT_LIMIT
            or not output.startswith(b"SSHIFT_LIST_V1\0")
            or not output.endswith(b"\0")
        ):
            raise ValueError("Invalid protocol")
        data = json.loads(output[15:-1].decode("ascii"), object_pairs_hook=_unique_fields)
        if (
            not isinstance(data, dict)
            or set(data) != {"version", "entries"}
            or type(data["version"]) is not int
            or data["version"] != 1
            or not isinstance(data["entries"], list)
            or len(data["entries"]) > ENTRY_LIMIT
        ):
            raise ValueError("Invalid listing")
        entries: list[Entry] = []
        seen: set[bytes] = set()
        for item in data["entries"]:
            if not isinstance(item, dict) or set(item) != {"name_hex", "kind", "size", "mtime_ns"}:
                raise ValueError("Invalid entry")
            name_hex, kind, size, mtime = (
                item["name_hex"], item["kind"], item["size"], item["mtime_ns"]
            )
            if (
                not isinstance(name_hex, str)
                or not re.fullmatch(r"[0-9a-f]{2,510}", name_hex)
                or len(name_hex) % 2
                or not isinstance(kind, str)
                or kind not in {"directory", "file", "symlink", "special"}
                or type(size) is not int
                or not 0 <= size <= 2**63 - 1
                or type(mtime) is not int
                or not -(2**63) <= mtime <= 2**63 - 1
            ):
                raise ValueError("Invalid metadata")
            raw = bytes.fromhex(name_hex)
            if raw in {b".", b".."} or b"/" in raw or b"\0" in raw or raw in seen:
                raise ValueError("Invalid name")
            seen.add(raw)
            try:
                name = raw.decode("utf-8")
            except UnicodeDecodeError:
                name = repr(raw)[2:-1]
                navigable = False
            else:
                navigable = not unsafe_text(name)
                if not navigable:
                    name = ascii(name)[1:-1]
            child = f"{path}/{name}" if path else name
            entries.append(
                {
                    "name": name,
                    "kind": kind,
                    "size": size,
                    "modified": datetime.fromtimestamp(mtime / 1e9, KST).isoformat(timespec="seconds"),
                    "mtime_ms": mtime // 1_000_000,
                    "path": child
                    if kind == "directory" and navigable and len(child.encode()) <= 1024
                    else None,
                    "operation_path": child
                    if kind in {"directory", "file"} and navigable and len(child.encode()) <= 1024
                    else None,
                }
            )
        return entries
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise DiagnosticError("invalid_response") from None


@dataclass
class _ListingResume:
    path: str
    cursor: str
    page: PageResume
    directories: bool = False


@dataclass
class Context:
    connection: ConnectionRequest
    expires: float
    session: SftpSession
    timer: asyncio.Task[None] | None = None
    listing_resume: _ListingResume | None = None


def sftp_command(connection: ConnectionRequest) -> list[str]:
    """Open one binary subsystem channel, preserving strict OpenSSH options."""
    command = ssh_command(connection, "sftp")
    command.remove("-n")
    index = command.index("SessionType=default")
    del command[index - 1:index + 1]  # -s selects the subsystem session type itself.
    index = command.index("--")
    command[index:index] = ["-s", "-o", "StdinNull=no", "-o", "ServerAliveInterval=30",
                            "-o", "ServerAliveCountMax=2"]
    return command


async def connect_sftp(connection: ConnectionRequest) -> SftpSession:
    return await SftpSession.connect(sftp_command(connection))


SessionFactory = Callable[[ConnectionRequest], Awaitable[SftpSession]]


class RemoteDownload(Protocol):
    size: int

    async def read(self) -> bytes: ...
    async def aclose(self) -> None: ...


class DownloadLease(AsyncIterator[bytes]):
    """Hold the shared SSH slot until response cleanup, including pre-read abort."""

    def __init__(self, service: BrowserService, key: str, remote: RemoteDownload,
                 verify: Callable[[], None] | None) -> None:
        self.service, self.key, self.remote, self.verify = service, key, remote, verify
        self.size = remote.size
        self.closed = False
        self.complete = False
        self.received = 0
        self.on_close: Callable[[], None] | None = None

    def __aiter__(self) -> DownloadLease:
        return self

    async def __anext__(self) -> bytes:
        if self.closed:
            raise StopAsyncIteration
        try:
            self.service._context(self.key)
            if self.verify:
                self.verify()
            chunk = await self.remote.read()
            if self.verify:
                self.verify()
            self.service._touch(self.key)
            if not isinstance(chunk, bytes):
                raise BrowserError("file_changed")
            self.received += len(chunk)
            if self.received > self.size or self.received > management.TRANSFER_LIMIT:
                raise BrowserError("transfer_limit")
            if not chunk:
                if self.received != self.size:
                    raise BrowserError("file_changed")
                self.complete = True
                raise StopAsyncIteration
            return chunk
        except StopAsyncIteration:
            raise
        except SftpError as error:
            raise self.service._translate(error) from None

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            if not self.complete:
                self.service.discard(self.key)
            await self.remote.aclose()
        finally:
            if self.key in self.service._contexts and not self.service._contexts[self.key].session.alive:
                self.service.discard(self.key)
            try:
                if self.on_close:
                    self.on_close()
            finally:
                self.service._slot.release()


class BrowserService:
    def __init__(
        self,
        session_factory: SessionFactory = connect_sftp,
        slot: threading.Lock | None = None,
        clock: Callable[[], float] = time.monotonic,
        permissions: Permissions | None = None,
        permission_scope: Callable[[ConnectionRequest], str] | None = None,
        metrics_runner: Callable[[ConnectionRequest], CommandRunner] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._slot = slot if slot is not None else threading.Lock()
        self._clock = clock
        self._contexts: dict[str, Context] = {}
        self._metrics_runner = metrics_runner or default_metrics_runner
        self.permissions = permissions if permissions is not None else MemoryPermissions()
        self.permission_scope = permission_scope or (
            lambda connection: json.dumps([connection.target, connection.root], ensure_ascii=True))

    def _permission_scope(self, context: Context) -> str:
        return self.permission_scope(context.connection)

    def discard(self, key: str) -> None:
        context = self._contexts.pop(key, None)
        if context is not None:
            context.session.close()
            if context.timer is not None and not context.timer.done():
                context.timer.get_loop().call_soon_threadsafe(context.timer.cancel)

    def close_all(self) -> None:
        for key in list(self._contexts):
            self.discard(key)

    async def aclose(self) -> None:
        contexts = list(self._contexts.values())
        self.close_all()
        await asyncio.gather(*(ctx.session.aclose() for ctx in contexts), return_exceptions=True)

    def _prune(self) -> None:
        now = self._clock()
        for key, ctx in list(self._contexts.items()):
            if ctx.expires <= now:
                self.discard(key)

    async def _expire(self, key: str) -> None:
        try:
            while key in self._contexts:
                delay = self._contexts[key].expires - self._clock()
                if delay <= 0:
                    self.discard(key)
                    return
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return

    @staticmethod
    def _translate(error: SftpError) -> Exception:
        return BrowserError(error.code) if error.code in BROWSER_ERRORS else DiagnosticError(error.code)

    async def _read(
        self,
        session: SftpSession,
        connection: ConnectionRequest,
        path: str,
        resume: PageResume | None,
    ) -> tuple[list[Entry], PageResume | None]:
        try:
            if resume is None and not hasattr(session, "read_page"):
                raw = await session.list(connection.root, path)
                pending = None
            else:
                page = await session.read_page(connection.root, path, resume)
                raw, pending = page.entries, page.resume
            # Keep the common metadata validation and safe display-name conversion.
            output = (
                b"SSHIFT_LIST_V1\0"
                + json.dumps({"version": 1, "entries": raw}).encode("ascii")
                + b"\0"
            )
            return parse_listing(output, path), pending
        except SftpError as error:
            raise self._translate(error) from None

    async def _read_directories(
        self,
        session: SftpSession,
        connection: ConnectionRequest,
        path: str,
        resume: PageResume | None,
    ) -> tuple[list[Entry], PageResume | None]:
        """Skip file names server-side; each response still holds at most one page."""
        scanned, started = 0, _scan_clock()
        while True:
            entries, resume = await self._read(session, connection, path, resume)
            scanned += len(entries)
            directories = [entry for entry in entries if entry["kind"] == "directory"]
            # Reading another page is safe only while nothing is held, so a reply never
            # exceeds ENTRY_LIMIT and no directory waits outside the SFTP handle.
            if (directories or resume is None or scanned >= DIRECTORY_SCAN_LIMIT
                    or _scan_clock() - started >= DIRECTORY_SCAN_SECONDS):
                return directories, resume

    async def _drop_listing(self, context: Context) -> None:
        resume = context.listing_resume
        if resume is None:
            return
        try:
            await context.session.release_listing(resume.page)
        except SftpError as error:
            if not resume.page.handle:
                context.listing_resume = None
            raise self._translate(error) from None
        context.listing_resume = None

    def _context(self, key: str) -> Context:
        context = self._contexts.get(key)
        if context is None:
            raise BrowserError("context_expired")
        if not context.session.alive:
            self.discard(key)
            raise BrowserError("connection_lost")
        return context

    def _result(
        self, key: str, path: str, entries: list[Entry], cursor: str | None = None,
    ) -> Listing:
        context = self._contexts[key]
        context.expires = self._clock() + CONTEXT_TTL
        result: Listing = {
            "context": key,
            "root": context.connection.root,
            "path": path,
            "parent": path.rpartition("/")[0] if path else None,
            "entries": entries,
        }
        grants = self.permissions.get(self._permission_scope(context))
        result["editable"] = path in grants
        result["editable_paths"] = sorted(grants)
        for entry in entries:
            entry["editable"] = (entry["operation_path"] in grants if entry["kind"] == "directory"
                                 else path in grants if entry["kind"] == "file" else False)
        if cursor is not None:
            result["more"] = True
            result["cursor"] = cursor
        return result

    async def set_permissions(self, request: PermissionRequest,
                              verify: Callable[[], None] | None = None) -> dict[str, object]:
        # Revocation can interrupt an upload/deletion in another context immediately.
        acquired = False
        try:
            if request.enabled:
                acquired = self._slot.acquire(blocking=False)
                if not acquired:
                    raise BrowserError("busy")
            self._prune()
            context = self._context(request.context)
            if verify:
                verify()
            if request.enabled:
                await self._drop_listing(context)
                kind = await context.session.management_kind(context.connection.root, request.path)
                if kind != "directory":
                    raise BrowserError("file_type")
                self._context(request.context)
                if verify:
                    verify()
            scope = self._permission_scope(context)
            self.permissions.set(scope, request.path, request.enabled)
            self._touch(request.context)
            grants = self.permissions.get(scope)
            return {"path": request.path, "editable": request.path in grants,
                    "editable_paths": sorted(grants)}
        except SftpError as error:
            if request.context in self._contexts and not self._contexts[request.context].session.alive:
                self.discard(request.context)
            raise self._translate(error) from None
        finally:
            if acquired:
                self._slot.release()

    async def open(self, connection: ConnectionRequest) -> Listing:
        if not self._slot.acquire(blocking=False):
            raise BrowserError("busy")
        session: SftpSession | None = None
        key: str | None = None
        try:
            self._prune()
            if len(self._contexts) >= CONTEXT_LIMIT:
                raise BrowserError("context_limit")
            try:
                async with asyncio.timeout(TIMEOUT_SECONDS):
                    session = await self._session_factory(connection)
                    entries, pending = await self._read(session, connection, "", None)
            except SftpError as error:
                raise self._translate(error) from None
            except TimeoutError:
                raise BrowserError("timeout") from None
            key = secrets.token_urlsafe(24)
            cursor = secrets.token_urlsafe(24) if pending is not None else None
            context = Context(connection, self._clock() + CONTEXT_TTL, session)
            if pending is not None and cursor is not None:
                context.listing_resume = _ListingResume("", cursor, pending)
            self._contexts[key] = context
            context.timer = asyncio.create_task(self._expire(key))
            return self._result(key, "", entries, cursor)
        except BaseException:
            if key is not None:
                self.discard(key)
            elif session is not None:
                await session.aclose()
            raise
        finally:
            self._slot.release()

    async def list(self, request: BrowseRequest) -> Listing:
        if not self._slot.acquire(blocking=False):
            raise BrowserError("busy")
        try:
            self._prune()
            context = self._context(request.context)
            try:
                read = self._read_directories if request.directories else self._read
                if request.cursor is None:
                    await self._drop_listing(context)
                    entries, pending = await read(
                        context.session, context.connection, request.path, None,
                    )
                else:
                    held = context.listing_resume
                    if (held is None or held.cursor != request.cursor
                            or held.path != request.path
                            or held.directories != request.directories):
                        raise BrowserError("listing_cursor")
                    entries, pending = await read(
                        context.session, context.connection, request.path, held.page,
                    )
            except BaseException:
                held = context.listing_resume
                if held is not None and not held.page.handle:
                    context.listing_resume = None
                if not context.session.alive:
                    self.discard(request.context)
                raise
            if request.context not in self._contexts:
                raise BrowserError("context_expired")
            cursor = None
            if pending is not None:
                cursor = secrets.token_urlsafe(24)
                context.listing_resume = _ListingResume(
                    request.path, cursor, pending, request.directories,
                )
            else:
                context.listing_resume = None
            return self._result(request.context, request.path, entries, cursor)
        finally:
            self._slot.release()

    async def storage(self, key: str) -> StorageSnapshot:
        if not self._slot.acquire(blocking=False):
            raise BrowserError("busy")
        try:
            self._prune()
            context = self._context(key)
            try:
                storages, partial = await context.session.storage(context.connection.root)
            except SftpError as error:
                if not context.session.alive:
                    self.discard(key)
                raise self._translate(error) from None
            except BaseException:
                if not context.session.alive:
                    self.discard(key)
                raise
            if key not in self._contexts:
                raise BrowserError("context_expired")
            context.expires = self._clock() + CONTEXT_TTL
            return {"context": key, "root": context.connection.root,
                    "storages": storages, "partial": partial}
        finally:
            self._slot.release()

    async def metrics(self, key: str, runner: CommandRunner | None = None) -> dict[str, object]:
        """Sample the connected host without using or closing its SFTP session."""
        if not self._slot.acquire(blocking=False):
            raise BrowserError("busy")
        try:
            self._prune()
            context = self._context(key)
            command_runner = runner or self._metrics_runner(context.connection)
            result = await command_runner(metrics_command(context.connection))
            if key not in self._contexts:
                raise BrowserError("context_expired")
            snapshot = interpret_metrics(result)
            context.expires = self._clock() + CONTEXT_TTL
            return {"context": key, **snapshot}
        finally:
            self._slot.release()

    def _touch(self, key: str) -> None:
        self._context(key).expires = self._clock() + CONTEXT_TTL

    def activity(self, key: str) -> None:
        """Renew a live context without acquiring the SSH slot or sending SFTP."""
        self._prune()
        self._touch(key)

    async def download(self, request: OperationRequest,
                       verify: Callable[[], None] | None = None) -> DownloadLease:
        if not self._slot.acquire(blocking=False):
            raise BrowserError("busy")
        remote: RemoteDownload | None = None
        try:
            self._prune()
            context = self._context(request.context)
            if verify:
                verify()
            await self._drop_listing(context)
            remote = await context.session.open_download(context.connection.root, request.path)
            if type(remote.size) is not int or not 0 <= remote.size <= management.TRANSFER_LIMIT:
                raise BrowserError("transfer_limit")
            if verify:
                verify()
            self._touch(request.context)
            return DownloadLease(self, request.context, remote, verify)
        except BaseException as error:
            try:
                if remote is not None:
                    await remote.aclose()
                if request.context in self._contexts and not self._contexts[request.context].session.alive:
                    self.discard(request.context)
            finally:
                self._slot.release()
            if isinstance(error, SftpError):
                raise self._translate(error) from None
            raise

    async def download_folder(self, request: OperationRequest,
                              verify: Callable[[], None] | None = None) -> DownloadLease:
        from sshift.folder_archive import ArchiveError, prepare

        if not self._slot.acquire(blocking=False):
            raise BrowserError("busy")
        remote: RemoteDownload | None = None
        try:
            self._prune()
            context = self._context(request.context)

            def authorized() -> None:
                self._prune()
                self._context(request.context)
                if verify:
                    verify()
                self._touch(request.context)

            async def directory(path: str, remaining: int) -> list[Entry]:
                pending: PageResume | None = None
                result: list[Entry] = []
                seen: set[str] = set()
                try:
                    while True:
                        authorized()
                        entries, pending = await self._read(
                            context.session, context.connection, path, pending,
                        )
                        authorized()
                        if len(result) + len(entries) > remaining:
                            raise BrowserError("archive_limit")
                        for entry in entries:
                            if entry["name"] in seen:
                                raise BrowserError("archive_entry")
                            seen.add(entry["name"])
                        result.extend(entries)
                        if pending is None:
                            return result
                finally:
                    if pending is not None and pending.handle and context.session.alive:
                        await context.session.release_listing(pending)

            async def file(path: str) -> RemoteDownload:
                authorized()
                return await context.session.open_download(context.connection.root, path)

            async with asyncio.timeout(management.TRANSFER_TIMEOUT):
                authorized()
                await self._drop_listing(context)
                remote = await prepare(request.path, directory, file, authorized)
                authorized()
            return DownloadLease(self, request.context, remote, authorized)
        except BaseException as error:
            try:
                if remote is not None:
                    await remote.aclose()
                if isinstance(error, (TimeoutError, asyncio.CancelledError)):
                    self.discard(request.context)
                if request.context in self._contexts and not self._contexts[request.context].session.alive:
                    self.discard(request.context)
            finally:
                self._slot.release()
            if isinstance(error, ArchiveError):
                raise BrowserError(error.code) from None
            if isinstance(error, SftpError):
                raise self._translate(error) from None
            if isinstance(error, TimeoutError):
                raise BrowserError("timeout") from None
            raise

    async def read_text(self, request: BrowseRequest,
                        verify: Callable[[], None] | None = None) -> dict[str, object]:
        if not self._slot.acquire(blocking=False):
            raise BrowserError("busy")
        try:
            self._prune()
            context = self._context(request.context)

            def authorized() -> None:
                self._context(request.context)
                if verify:
                    verify()
                self._touch(request.context)

            authorized()
            async with asyncio.timeout(management.TRANSFER_TIMEOUT):
                await self._drop_listing(context)
                result = await context.session.read_text(
                    context.connection.root, request.path, verify=authorized,
                )
                authorized()
                if (not isinstance(result, tuple) or len(result) != 2
                        or not isinstance(result[0], bytes) or not isinstance(result[1], str)
                        or not re.fullmatch(r"[0-9a-f]{64}", result[1])):
                    raise SftpError("invalid_response")
                content, revision = result
                value = text_editor.decode_content(content)
            return {"context": request.context, "path": request.path,
                    "content": value, "revision": revision, "size": len(content)}
        except BaseException as error:
            if isinstance(error, SftpError) and error.code == "invalid_response":
                self.discard(request.context)
            if request.context in self._contexts and not self._contexts[request.context].session.alive:
                self.discard(request.context)
            if isinstance(error, SftpError):
                raise self._translate(error) from None
            if isinstance(error, TimeoutError):
                self.discard(request.context)
                raise BrowserError("timeout") from None
            raise
        finally:
            self._slot.release()

    async def save_text(self, request: text_editor.SaveRequest, chunks: AsyncIterable[bytes],
                        verify: Callable[[], None] | None = None) -> dict[str, object]:
        if not self._slot.acquire(blocking=False):
            raise BrowserError("busy")
        try:
            self._prune()
            context = self._context(request.context)
            scope = self._permission_scope(context)
            parent = request.path.rpartition("/")[0]

            def authorized() -> None:
                self._context(request.context)
                if verify:
                    verify()
                management.require_editable(self.permissions.get(scope), parent)
                self._touch(request.context)

            def before_publish() -> None:
                try:
                    authorized()
                except management.ManagementError as error:
                    if error.code == "management_blocked":
                        raise SftpError("management_blocked") from None
                    raise

            # Do not consume an upload body or send SFTP before checking the exact grant.
            authorized()
            async with asyncio.timeout(management.TRANSFER_TIMEOUT):
                content = await text_editor.collect_content(chunks, request.size, authorized)
                await self._drop_listing(context)
                result = await context.session.save_text(
                    context.connection.root, request.path, content, request.revision,
                    before_publish=before_publish,
                )
                authorized()
                if (not isinstance(result, dict) or set(result) != {"path", "size", "revision"}
                        or result["path"] != request.path or type(result["size"]) is not int
                        or result["size"] != len(content) or not isinstance(result["revision"], str)
                        or not re.fullmatch(r"[0-9a-f]{64}", result["revision"])):
                    raise SftpError("invalid_response")
            return {"context": request.context, **result}
        except BaseException as error:
            if isinstance(error, SftpError) and error.code == "invalid_response":
                self.discard(request.context)
            if request.context in self._contexts and not self._contexts[request.context].session.alive:
                self.discard(request.context)
            if isinstance(error, SftpError):
                raise self._translate(error) from None
            if isinstance(error, TimeoutError):
                self.discard(request.context)
                raise BrowserError("timeout") from None
            raise
        finally:
            self._slot.release()

    async def operate(self, request: OperationRequest, chunks: AsyncIterable[bytes] | None = None,
                      verify: Callable[[], None] | None = None) -> dict[str, object]:
        management.require_operation_enabled(request.operation)
        if not self._slot.acquire(blocking=False):
            raise BrowserError("busy")
        session: SftpSession | None = None
        try:
            self._prune()
            context = self._context(request.context)
            if verify:
                verify()
            scope = self._permission_scope(context)
            required_path: str | None = request.path if request.overwrite else None
            source_kind: str | None = None
            if request.operation in {"delete", "move", "rename"}:
                grants = self.permissions.get(scope)
                parent = request.path.rpartition("/")[0]
                if request.path not in grants and parent not in grants:
                    management.require_editable(grants, parent)
                # A parent's grant covers its files, never its child directories.
                await self._drop_listing(context)
                source_kind = await context.session.management_kind(context.connection.root, request.path)
                required_path = request.path if source_kind == "directory" else parent
            if required_path is not None:
                management.require_editable(self.permissions.get(scope), required_path)
            destination_parent = (request.destination.rpartition("/")[0]
                                  if request.operation == "move" and request.destination is not None else None)
            if destination_parent is not None:
                management.require_editable(self.permissions.get(scope), destination_parent)
            await self._drop_listing(context)
            session, root = context.session, context.connection.root
            received = 0

            def authorized() -> None:
                self._context(request.context)
                if verify:
                    verify()
                try:
                    grants = self.permissions.get(scope)
                    if required_path is not None:
                        management.require_editable(grants, required_path)
                    if destination_parent is not None:
                        management.require_editable(grants, destination_parent)
                except management.ManagementError as error:
                    if error.code == "management_blocked":
                        raise SftpError("management_blocked") from None
                    raise
                self._touch(request.context)

            def directory_authorized(path: str) -> None:
                authorized()
                try:
                    management.require_editable(self.permissions.get(scope), path)
                except management.ManagementError as error:
                    if error.code == "management_blocked":
                        raise SftpError("management_blocked") from None
                    raise

            def source_authorized(kind: str) -> None:
                if kind not in {"file", "directory"}:
                    raise SftpError("file_type")
                actual = request.path if kind == "directory" else request.path.rpartition("/")[0]
                directory_authorized(actual)

            async def checked_chunks() -> AsyncIterator[bytes]:
                nonlocal received
                assert chunks is not None and request.size is not None
                async for chunk in chunks:
                    authorized()
                    if not isinstance(chunk, bytes):
                        raise ValueError("Invalid file chunk")
                    received += len(chunk)
                    if received > management.TRANSFER_LIMIT or received > request.size:
                        raise BrowserError("transfer_limit")
                    yield chunk
                authorized()
                if received != request.size:
                    raise BrowserError("file_changed")

            async with asyncio.timeout(management.TRANSFER_TIMEOUT):
                if request.operation == "upload":
                    if chunks is None or request.size is None or request.destination is None:
                        raise ValueError("Invalid upload")
                    if request.overwrite:
                        result = await session.upload(root, request.destination, checked_chunks(),
                                                      before_publish=authorized, overwrite=True)
                    else:
                        result = await session.upload(root, request.destination, checked_chunks(),
                                                      before_publish=authorized)
                elif request.operation == "mkdir":
                    assert request.destination is not None
                    await session.mkdir(root, request.destination)
                    result = {"path": request.destination}
                elif request.operation == "delete":
                    authorized()
                    await session.remove(root, request.path, recursive=request.recursive,
                                         authorize_directory=directory_authorized)
                    result = {"path": request.path}
                elif request.operation in {"move", "rename"}:
                    assert request.destination is not None
                    authorized()
                    await session.move(root, request.path, request.destination,
                                       authorize_source=source_authorized)
                    result = {"path": request.destination}
                else:
                    raise ValueError("Invalid operation")
            authorized()
            if request.operation in {"delete", "move", "rename"}:
                self.permissions.relocate(scope, request.path,
                                          None if request.operation == "delete" else request.destination)
            return dict(result)
        except BaseException as error:
            if request.context in self._contexts and not self._contexts[request.context].session.alive:
                self.discard(request.context)
            if isinstance(error, SftpError):
                if error.code == "operation_failed" and session is not None and not session.alive:
                    raise BrowserError("connection_lost") from None
                raise self._translate(error) from None
            if isinstance(error, TimeoutError):
                self.discard(request.context)
                raise BrowserError("timeout") from None
            raise
        finally:
            self._slot.release()

    def close(self, key: str) -> None:
        # Lifecycle invalidation must stop an in-flight channel as well.
        self.discard(key)
