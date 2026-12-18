"""Build bounded ZIP downloads in memory using validated SFTP operations."""

from __future__ import annotations

import io
import stat
import zipfile
from collections.abc import Awaitable, Buffer, Callable
from typing import TYPE_CHECKING

from sshift import management

if TYPE_CHECKING:
    from sshift.ssh_browser import Entry, RemoteDownload

ENTRY_LIMIT = 2000
DEPTH_LIMIT = 16
CHUNK_SIZE = 32768


class ArchiveError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def safe_path(path: str) -> bool:
    """Exclude names interpreted as separators or drive paths by ZIP clients."""
    return (isinstance(path, str) and bool(path) and "\\" not in path and ":" not in path
            and "\0" not in path and all(part not in {"", ".", ".."}
                                          for part in path.split("/")))


class _BoundedBuffer(io.BytesIO):
    def write(self, data: Buffer, /) -> int:
        if self.tell() + memoryview(data).nbytes > management.TRANSFER_LIMIT:
            raise ArchiveError("transfer_limit")
        return super().write(data)


class ArchiveDownload:
    """Own the one archive buffer until its HTTP response lease is closed."""

    def __init__(self, buffer: _BoundedBuffer) -> None:
        self.buffer = buffer
        self.size = buffer.seek(0, io.SEEK_END)
        buffer.seek(0)

    async def read(self) -> bytes:
        return self.buffer.read(CHUNK_SIZE)

    async def aclose(self) -> None:
        self.buffer.close()


async def prepare(
    path: str,
    read_directory: Callable[[str, int], Awaitable[list[Entry]]],
    open_download: Callable[[str], Awaitable[RemoteDownload]],
    authorized: Callable[[], None],
) -> ArchiveDownload:
    """Fully close each listing before acquiring a file's SFTP stream handle."""
    if path and not safe_path(path):
        raise ArchiveError("archive_entry")
    buffer = _BoundedBuffer()
    count, received = 0, 0
    prefix = path.rsplit("/", 1)[-1] if path else ""

    def directory(archive: zipfile.ZipFile, name: str) -> None:
        info = zipfile.ZipInfo(name + "/")
        info.external_attr = ((stat.S_IFDIR | 0o755) << 16) | 0x10
        archive.writestr(info, b"")

    async def walk(archive: zipfile.ZipFile, remote_path: str, zip_path: str,
                   depth: int) -> None:
        nonlocal count, received
        authorized()
        entries = await read_directory(remote_path, ENTRY_LIMIT - count)
        count += len(entries)
        # Validate the entire page set before a file download begins.
        for entry in entries:
            operation_path = entry["operation_path"]
            expected = f"{remote_path}/{entry['name']}" if remote_path else entry["name"]
            if (entry["kind"] not in {"file", "directory"}
                    or operation_path is None or operation_path != expected
                    or not safe_path(operation_path)):
                raise ArchiveError("archive_entry")
        if entries and depth >= DEPTH_LIMIT:
            raise ArchiveError("archive_limit")
        for entry in entries:
            authorized()
            child = f"{zip_path}/{entry['name']}" if zip_path else entry["name"]
            operation_path = entry["operation_path"]
            assert operation_path is not None
            if entry["kind"] == "directory":
                directory(archive, child)
                await walk(archive, operation_path, child, depth + 1)
                continue
            if received + entry["size"] > management.TRANSFER_LIMIT:
                raise ArchiveError("transfer_limit")
            remote = await open_download(operation_path)
            try:
                authorized()
                if (type(remote.size) is not int or remote.size != entry["size"]
                        or not 0 <= remote.size <= management.TRANSFER_LIMIT):
                    raise ArchiveError("file_changed")
                size = 0
                with archive.open(child, "w") as writer:
                    while True:
                        authorized()
                        chunk = await remote.read()
                        authorized()
                        if not isinstance(chunk, bytes):
                            raise ArchiveError("file_changed")
                        size += len(chunk)
                        received += len(chunk)
                        if received > management.TRANSFER_LIMIT:
                            raise ArchiveError("transfer_limit")
                        if size > remote.size or (not chunk and size != remote.size):
                            raise ArchiveError("file_changed")
                        if not chunk:
                            break
                        writer.write(chunk)
            finally:
                await remote.aclose()

    try:
        authorized()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6, allowZip64=False) as archive:
            if prefix:
                count = 1
                directory(archive, prefix)
            await walk(archive, path, prefix, 0)
        authorized()
        return ArchiveDownload(buffer)
    except BaseException:
        buffer.close()
        raise
