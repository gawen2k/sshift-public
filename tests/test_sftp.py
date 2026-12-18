"""Persistent SFTP uses a memory protocol peer, never a real SSH connection."""

import asyncio
import os
import stat
import struct
import subprocess
import sys

import pytest

from sshift import sftp
from sshift.ssh_browser import BrowseRequest, BrowserError, BrowserService
from sshift.ssh_diagnostics import ConnectionRequest


def number(value):
    return struct.pack(">I", value)


def string(value):
    return number(len(value)) + value


def attrs(mode=stat.S_IFDIR | 0o755, size=4096, mtime=123):
    return (number(15) + struct.pack(">Q", size) + number(1000) + number(1000)
            + number(mode) + number(200) + number(mtime))


def frame(kind, body):
    payload = bytes([kind]) + body
    return number(len(payload)) + payload


def status(request, code):
    return frame(101, number(request) + number(code) + string(b"PRIVATE REMOTE DETAIL") + string(b""))


def take_string(data, offset=0):
    size = struct.unpack(">I", data[offset:offset + 4])[0]
    return data[offset + 4:offset + 4 + size], offset + 4 + size


class MemoryServer:
    def __init__(self):
        self.directories = {b"/": attrs(), b"/data": attrs(), b"/data/folder": attrs()}
        self.listings = {b"/data": [(b"folder", attrs()),
                                  (b"file.txt", attrs(stat.S_IFREG | 0o644, 8)),
                                  (b"shortcut", attrs(stat.S_IFLNK | 0o777, 5)),
                                  (b"pipe", attrs(stat.S_IFIFO | 0o600, 0)),
                                  (b"\xff\n", attrs(stat.S_IFDIR | 0o755, 3))],
                         b"/data/folder": []}
        self.files = {b"/proc/self/mountinfo": b"24 1 8:1 / / rw - ext4 /dev/a rw\n"}
        self.capacity = {b"/data": (4096, 4096, 100, 30, 25, 0, 0, 0, 77, 0, 255)}
        self.extensions = [(b"statvfs@openssh.com", b"2")]
        self.version = 3
        self.requests = []
        self.handles = {}
        self.realpaths = {}
        self.block_kind = None
        self.blocked = asyncio.Event()
        self.tamper = None
        self.changed = False
        self.longname = b"ignored"
        self.batches = {}

    def reply(self, payload):
        kind = payload[0]
        self.requests.append(payload)
        if kind == 1:
            return frame(2, number(self.version)
                         + b"".join(string(key) + string(value) for key, value in self.extensions))
        request = struct.unpack(">I", payload[1:5])[0]
        data = payload[5:]
        if kind == self.block_kind:
            self.blocked.set()
            return b""
        if kind in {7, 16, 11, 3}:
            path, _ = take_string(data)
            if kind == 7:
                if path not in self.directories:
                    response = status(request, 2)
                else:
                    response = frame(105, number(request) + self.directories[path])
            elif kind == 16:
                canonical = self.realpaths.get(path, path)
                response = frame(104, number(request) + number(1)
                                 + string(canonical) + string(b"") + number(0))
            else:
                if kind == 3 and path not in self.files:
                    response = status(request, 2)
                else:
                    handle = f"handle-{len(self.handles)}".encode()
                    self.handles[handle] = (kind, path, False)
                    response = frame(102, number(request) + string(handle))
        elif kind == 12:
            handle, _ = take_string(data)
            _, path, read = self.handles[handle]
            batches = self.batches.get(path, [self.listings[path]])
            if int(read) >= len(batches):
                response = status(request, 1)
            else:
                self.handles[handle] = (11, path, int(read) + 1)
                entries = batches[int(read)]
                if entries:
                    response = frame(104, number(request) + number(len(entries))
                                     + b"".join(string(name) + string(self.longname) + metadata
                                                for name, metadata in entries))
                else:
                    response = status(request, 1)
            if self.changed:
                self.directories[path] = attrs(mtime=124)
        elif kind == 4:
            handle, _ = take_string(data)
            self.handles.pop(handle)
            response = status(request, 0)
        elif kind == 5:
            handle, offset = take_string(data)
            position, length = struct.unpack(">QI", data[offset:])
            _, path, _ = self.handles[handle]
            value = self.files[path][position:position + length]
            response = (frame(103, number(request) + string(value)) if value
                        else status(request, 1))
        elif kind == 200:
            extension, offset = take_string(data)
            assert extension == b"statvfs@openssh.com"
            path, _ = take_string(data, offset)
            response = (frame(201, number(request) + struct.pack(">11Q", *self.capacity[path]))
                        if path in self.capacity else status(request, 3))
        else:
            raise AssertionError(f"Unexpected mutating SFTP request: {kind}")
        return self.tamper(kind, response) if self.tamper else response


class ManagementServer(MemoryServer):
    """A separate peer opts into writes; existing read-only peers still reject them."""

    def __init__(self):
        super().__init__()
        self.opened = []
        self.fail_kind = None
        self.files[b"/data/file.txt"] = b"contents"
        self.directories[b"/data/file.txt"] = attrs(stat.S_IFREG | 0o644, 8)

    def metadata(self, path):
        return self.directories[path]

    def touch(self, path):
        metadata = self.directories[path]
        mode = struct.unpack_from(">I", metadata, 20)[0]
        size = struct.unpack_from(">Q", metadata, 4)[0]
        mtime = struct.unpack_from(">I", metadata, 28)[0]
        self.directories[path] = attrs(mode, size, mtime + 1)

    def publish_entry(self, path):
        parent, _, name = path.rpartition(b"/")
        self.listings.setdefault(parent, [])
        self.listings[parent] = [(key, value) for key, value in self.listings[parent] if key != name]
        self.listings[parent].append((name, self.directories[path]))
        self.touch(parent)

    def forget_entry(self, path):
        parent, _, name = path.rpartition(b"/")
        self.listings[parent] = [(key, value) for key, value in self.listings.get(parent, []) if key != name]
        self.directories.pop(path, None)
        self.files.pop(path, None)
        self.listings.pop(path, None)
        self.touch(parent)

    def add_file(self, path, data, mode=0o644):
        self.files[path] = data
        self.directories[path] = attrs(stat.S_IFREG | mode, len(data))
        self.publish_entry(path)

    def add_directory(self, path):
        self.directories[path] = attrs()
        self.listings[path] = []
        self.publish_entry(path)

    def reply(self, payload):
        kind = payload[0]
        if kind not in {3, 6, 8, 10, 13, 14, 15, 18, 200}:
            return super().reply(payload)
        extension = None
        if kind == 200:
            extension, _ = take_string(payload[5:])
            if extension not in {b"fsync@openssh.com", b"posix-rename@openssh.com"}:
                return super().reply(payload)
        self.requests.append(payload)
        request = struct.unpack(">I", payload[1:5])[0]
        data = payload[5:]
        if kind == self.block_kind:
            self.blocked.set()
            return b""
        if kind == self.fail_kind:
            return status(request, 4)
        if kind == 3:
            path, offset = take_string(data)
            flags = struct.unpack_from(">I", data, offset)[0]
            self.opened.append((path, flags, data[offset + 4:]))
            if flags & 2:
                assert flags == 2 | 8 | 32, "uploads must exclusively create a temporary file"
                assert data[offset + 4:] == number(4) + number(0o600)
                if path in self.directories:
                    return status(request, 4)
                self.add_file(path, b"", 0o600)
            elif path not in self.files:
                return status(request, 2)
            handle = f"handle-{len(self.handles)}".encode()
            self.handles[handle] = (3, path, False)
            response = frame(102, number(request) + string(handle))
        elif kind == 8:
            handle, _ = take_string(data)
            _, path, _ = self.handles[handle]
            response = frame(105, number(request) + self.metadata(path))
        elif kind == 6:
            handle, offset = take_string(data)
            position = struct.unpack_from(">Q", data, offset)[0]
            body, end = take_string(data, offset + 8)
            assert end == len(data) and len(body) <= sftp.TRANSFER_CHUNK
            _, path, _ = self.handles[handle]
            assert position == len(self.files[path]), "upload offsets must be sequential"
            self.files[path] += body
            self.directories[path] = attrs(stat.S_IFREG | 0o600, len(self.files[path]), 124)
            response = status(request, 0)
        elif kind == 10:
            handle, offset = take_string(data)
            assert data[offset:offset + 4] == number(4)
            permissions = struct.unpack_from(">I", data, offset + 4)[0]
            assert len(data) == offset + 8
            _, path, _ = self.handles[handle]
            self.directories[path] = attrs(stat.S_IFREG | permissions, len(self.files[path]), 124)
            response = status(request, 0)
        elif kind == 14:
            path, offset = take_string(data)
            assert data[offset:] == number(4) + number(0o700)
            if path in self.directories:
                return status(request, 4)
            self.add_directory(path)
            response = status(request, 0)
        elif kind in {13, 15}:
            path, _ = take_string(data)
            if path not in self.directories:
                return status(request, 2)
            directory = stat.S_ISDIR(struct.unpack_from(">I", self.directories[path], 20)[0])
            if directory != (kind == 15) or (directory and self.listings.get(path)):
                return status(request, 4)
            self.forget_entry(path)
            response = status(request, 0)
        elif kind == 18 or extension == b"posix-rename@openssh.com":
            if kind == 200:
                _, offset = take_string(data)
                data = data[offset:]
            old, offset = take_string(data)
            new, _ = take_string(data, offset)
            if new in self.directories:
                if kind == 18:
                    return status(request, 4)
                if not stat.S_ISREG(struct.unpack_from(">I", self.directories[new], 20)[0]):
                    return status(request, 4)
                self.forget_entry(new)
            if old not in self.directories:
                return status(request, 2)
            parent, _, name = old.rpartition(b"/")
            self.listings[parent] = [(key, value) for key, value in self.listings[parent] if key != name]
            self.touch(parent)
            for mapping in [self.directories, self.files, self.listings]:
                replacements = [(key, new + key[len(old):], value) for key, value in mapping.items()
                                if key == old or key.startswith(old + b"/")]
                for key, replacement, value in replacements:
                    del mapping[key]
                    mapping[replacement] = value
            self.publish_entry(new)
            response = status(request, 0)
        else:
            response = status(request, 0)
        return self.tamper(kind, response) if self.tamper else response


class MemoryWriter:
    def __init__(self, process):
        self.process = process

    def write(self, data):
        assert struct.unpack(">I", data[:4])[0] == len(data) - 4
        response = self.process.server.reply(data[4:])
        if response:
            self.process.stdout.feed_data(response)

    async def drain(self):
        await asyncio.sleep(0)

    def close(self):
        pass


class MemoryProcess:
    pid = 987654321

    def __init__(self, server):
        self.server = server
        self.stdin = MemoryWriter(self)
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.returncode = None
        self.killed = False
        self.reaped = 0
        self.finished = asyncio.Event()

    def kill(self, *_):
        if self.returncode is None:
            self.killed = True
            self.returncode = -9
            self.stdout.feed_eof()
            self.stderr.feed_eof()
            self.finished.set()

    async def wait(self):
        await self.finished.wait()
        self.reaped += 1
        return self.returncode


async def connect(monkeypatch, server):
    process = MemoryProcess(server)
    calls = []

    async def create(*command, **options):
        calls.append((command, options))
        return process

    monkeypatch.setattr(sftp.asyncio, "create_subprocess_exec", create)
    monkeypatch.setattr(sftp.os, "killpg", process.kill)
    session = await sftp.SftpSession.connect(["ssh", "-T", "-s", "example", "sftp"], pass_fds=(4,))
    return session, process, calls


def install_collision(server, path, kind):
    if kind == "file":
        server.add_file(path, b"original content")
    elif kind == "directory":
        server.add_directory(path)
        server.add_file(path + b"/preserved", b"nested original")
    elif kind == "attributes-absent":
        server.directories[path] = number(0)
        server.publish_entry(path)
    else:
        mode = stat.S_IFLNK if kind == "link" else stat.S_IFIFO
        server.directories[path] = attrs(mode | 0o600, 8)
        server.realpaths[path] = b"/outside"
        server.publish_entry(path)


def test_connection_reuses_one_process_and_metadata_preserves_raw_names(monkeypatch):
    async def run():
        server = MemoryServer()
        session, process, calls = await connect(monkeypatch, server)
        entries = await session.list("/data", "")
        assert [entry["kind"] for entry in entries] == [
            "directory", "file", "symlink", "special", "directory",
        ]
        assert entries[-1]["name_hex"] == "ff0a"
        assert entries[1]["size"] == 8
        assert entries[1]["mtime_ns"] == 123_000_000_000
        storages, partial = await session.storage("/data")
        assert not partial
        assert storages == [{"path": "", "filesystem": "ext4", "status": "ok",
                             "total": 409600, "used": 286720, "available": 102400}]
        assert await session.list("/data", "folder") == []
        assert len(calls) == 1 and session.alive
        command, options = calls[0]
        assert command == ("ssh", "-T", "-s", "example", "sftp")
        assert options["stdin"] == subprocess.PIPE
        assert options["start_new_session"] and options["pass_fds"] == (4,)
        assert options["env"]["SSH_ASKPASS_REQUIRE"] == "never"
        assert options["env"]["LC_ALL"] == "C"
        await session.aclose()
        await session.aclose()
        assert process.killed and process.reaped == 1 and not session.alive
        assert not server.handles

    asyncio.run(run())


@pytest.mark.parametrize("root,path", [("/data", "../escape"), ("/data", "/absolute"),
                                       ("relative", ""), ("/data", "a//b"),
                                       ("/data", "bad\nname"), ("/data", "x" * 1025)])
def test_invalid_paths_do_not_send_remote_requests(monkeypatch, root, path):
    async def run():
        server = MemoryServer()
        session, _, _ = await connect(monkeypatch, server)
        with pytest.raises(sftp.SftpError, match="invalid_path"):
            await session.list(root, path)
        assert len(server.requests) == 1
        assert session.alive
        await session.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["root-link", "ancestor-link", "realpath", "file"])
def test_symlinks_and_canonical_escape_are_rejected_before_opendir(monkeypatch, kind):
    async def run():
        server = MemoryServer()
        path = "folder" if kind == "ancestor-link" else ""
        if kind == "realpath":
            server.realpaths[b"/data"] = b"/outside"
        elif kind == "file":
            server.directories[b"/data"] = attrs(stat.S_IFREG | 0o644)
        else:
            target = b"/data/folder" if path else b"/data"
            server.directories[target] = attrs(stat.S_IFLNK | 0o777)
        session, _, _ = await connect(monkeypatch, server)
        with pytest.raises(sftp.SftpError, match="root_unavailable" if kind == "file"
                           else "root_symlink"):
            await session.list("/data", path)
        assert not any(request[0] == 11 for request in server.requests)
        assert session.alive
        await session.aclose()

    asyncio.run(run())


def test_directory_change_rejects_entire_listing_and_closes_handle(monkeypatch):
    async def run():
        server = MemoryServer()
        server.changed = True
        session, _, _ = await connect(monkeypatch, server)
        with pytest.raises(sftp.SftpError, match="directory_changed"):
            await session.list("/data", "")
        assert not server.handles and session.alive
        await session.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["duplicate", "slash", "nul", "long", "size", "mode",
                                   "missing", "flags", "truncated-time"])
def test_untrusted_names_and_attrs_are_rejected_without_partial_results(monkeypatch, mode):
    async def run():
        server = MemoryServer()
        metadata = attrs(stat.S_IFREG | 0o644, 10)
        name = b"safe"
        if mode == "duplicate":
            server.listings[b"/data"] = [(name, metadata), (name, metadata)]
        else:
            name = {"slash": b"bad/name", "nul": b"bad\0name", "long": b"x" * 256}.get(mode, name)
            metadata = {"size": attrs(size=2**63), "mode": attrs(mode=2**16),
                        "missing": number(0), "flags": number(16),
                        "truncated-time": attrs()[:-2]}.get(mode, metadata)
            server.listings[b"/data"] = [(name, metadata)]
        session, process, _ = await connect(monkeypatch, server)
        with pytest.raises(sftp.SftpError, match="invalid_response"):
            await session.list("/data", "")
        assert not session.alive
        await session.aclose()
        assert process.killed and process.reaped == 1

    asyncio.run(run())


def test_read_page_continues_past_the_entry_limit_without_repeating_names(monkeypatch):
    async def run():
        server = MemoryServer()
        names = [(f"f{index:04d}".encode(), attrs(stat.S_IFREG | 0o644, index))
                 for index in range(2005)]
        server.batches[b"/data"] = [names[:2000], names[2000:]]
        session, _, _ = await connect(monkeypatch, server)
        first = await session.read_page("/data", "", None)
        assert len(first.entries) == 2000 and first.resume is not None and server.handles
        assert first.entries[0]["name_hex"] == b"f0000".hex()
        assert first.entries[-1]["name_hex"] == b"f1999".hex()
        second = await session.read_page("/data", "", first.resume)
        assert [item["name_hex"] for item in second.entries] == [
            b"f2000".hex(), b"f2001".hex(), b"f2002".hex(), b"f2003".hex(), b"f2004".hex(),
        ]
        assert second.resume is None and not server.handles and session.alive
        await session.aclose()

    asyncio.run(run())


def test_read_page_stops_on_the_byte_budget_and_resumes_in_order(monkeypatch):
    async def run():
        server = MemoryServer()
        server.longname = b"x" * 10000
        names = [(f"n{index:04d}".encode(), attrs(stat.S_IFREG | 0o644)) for index in range(250)]
        server.batches[b"/data"] = [[item] for item in names]
        session, _, _ = await connect(monkeypatch, server)
        pages = []
        resume = None
        for _ in range(6):
            page = await session.read_page("/data", "", resume)
            pages.append(page.entries)
            resume = page.resume
            if resume is None:
                break
        else:
            raise AssertionError("paged listing did not finish")
        assert len(pages) >= 2 and len(pages[0]) < 250
        assert [item["name_hex"] for page in pages for item in page] == [name.hex() for name, _ in names]
        assert not server.handles and session.alive
        await session.aclose()

    asyncio.run(run())


def test_changed_page_is_discarded_and_its_handle_is_closed(monkeypatch):
    async def run():
        server = MemoryServer()
        server.changed = True
        server.listings[b"/data"] = [(f"f{index:04d}".encode(), attrs(stat.S_IFREG | 0o644))
                                     for index in range(2001)]
        session, _, _ = await connect(monkeypatch, server)
        with pytest.raises(sftp.SftpError, match="directory_changed"):
            await session.read_page("/data", "", None)
        assert not server.handles and session.alive
        await session.aclose()

    asyncio.run(run())


def test_browser_pages_until_complete_and_storage_keeps_the_handle(monkeypatch):
    async def run():
        server = MemoryServer()
        names = [(f"f{index:04d}".encode(), attrs(stat.S_IFREG | 0o644)) for index in range(2005)]
        server.batches[b"/data"] = [names[:2000], names[2000:]]

        async def factory(connection):
            assert connection.root == "/data"
            session, _, _ = await connect(monkeypatch, server)
            return session

        service = BrowserService(factory)
        opened = await service.open(ConnectionRequest("site", "/data"))
        assert len(opened["entries"]) == 2000 and opened["more"] is True
        assert len(opened["cursor"]) == 32 and len(server.handles) == 1
        with pytest.raises(BrowserError, match="이어서") as error:
            await service.list(BrowseRequest(opened["context"], "", "b" * 32))
        assert error.value.code == "listing_cursor" and len(server.handles) == 1
        await service.storage(opened["context"])
        assert len(server.handles) == 1
        rest = await service.list(BrowseRequest.parse({
            "context": opened["context"], "path": "", "cursor": opened["cursor"],
        }))
        assert len(rest["entries"]) == 5 and "more" not in rest and "cursor" not in rest
        assert not server.handles
        assert [item["name"] for item in [*opened["entries"], *rest["entries"]]] == [
            f"f{index:04d}" for index in range(2005)
        ]
        restart = await service.list(BrowseRequest(opened["context"], ""))
        assert len(restart["entries"]) == 2000 and restart["cursor"] != opened["cursor"]
        assert len(server.handles) == 1
        service.close(opened["context"])
        await service.aclose()

    asyncio.run(run())


def test_browser_folder_only_listing_skips_file_pages_server_side(monkeypatch):
    async def run():
        server = MemoryServer()
        files = [(f"f{index:05d}".encode(), attrs(stat.S_IFREG | 0o644)) for index in range(7000)]
        folders = [(b"sub-a", attrs()), (b"sub-b", attrs())]
        batches = [files[index:index + 1000] for index in range(0, 7000, 1000)]
        batches.insert(5, folders)
        server.batches[b"/data"] = batches

        async def factory(connection):
            session, _, _ = await connect(monkeypatch, server)
            return session

        service = BrowserService(factory)
        opened = await service.open(ConnectionRequest("site", "/data"))
        context = opened["context"]
        first = await service.list(BrowseRequest.parse(
            {"context": context, "path": "", "directories": True},
        ))
        # Files before the folders are skipped inside one request, never sent to the browser.
        assert [item["name"] for item in first["entries"]] == ["sub-a", "sub-b"]
        assert all(item["kind"] == "directory" for item in first["entries"])
        assert first["more"] is True and len(server.handles) == 1
        with pytest.raises(BrowserError) as error:
            await service.list(BrowseRequest(context, "", first["cursor"]))
        assert error.value.code == "listing_cursor" and len(server.handles) == 1
        rest = await service.list(BrowseRequest(context, "", first["cursor"], directories=True))
        assert rest["entries"] == [] and "more" not in rest and not server.handles
        service.close(context)
        await service.aclose()

    asyncio.run(run())


def test_folder_only_listing_answers_with_a_cursor_after_the_scan_limit(monkeypatch):
    async def run():
        server = MemoryServer()
        files = [(f"f{index:05d}".encode(), attrs(stat.S_IFREG | 0o644)) for index in range(5000)]
        server.batches[b"/data"] = [files[index:index + 1000] for index in range(0, 5000, 1000)]
        monkeypatch.setattr("sshift.ssh_browser.DIRECTORY_SCAN_LIMIT", 2000)

        async def factory(connection):
            session, _, _ = await connect(monkeypatch, server)
            return session

        service = BrowserService(factory)
        opened = await service.open(ConnectionRequest("site", "/data"))
        request = BrowseRequest(opened["context"], "", None, directories=True)
        pages = [await service.list(request)]
        while pages[-1].get("more"):
            pages.append(await service.list(
                BrowseRequest(opened["context"], "", pages[-1]["cursor"], directories=True),
            ))
            assert len(pages) < 10
        assert [len(page["entries"]) for page in pages] == [0, 0, 0]
        assert not server.handles
        service.close(opened["context"])
        await service.aclose()

    asyncio.run(run())


def test_folder_only_listing_answers_with_a_cursor_after_the_scan_time(monkeypatch):
    async def run():
        server = MemoryServer()
        files = [(f"f{index:05d}".encode(), attrs(stat.S_IFREG | 0o644)) for index in range(5000)]
        server.batches[b"/data"] = [files[index:index + 1000] for index in range(0, 5000, 1000)]
        clock = iter([0.0, 1.0, 6.0])
        monkeypatch.setattr("sshift.ssh_browser._scan_clock", lambda: next(clock))

        async def factory(connection):
            session, _, _ = await connect(monkeypatch, server)
            return session

        service = BrowserService(factory, clock=lambda: 0.0)
        opened = await service.open(ConnectionRequest("site", "/data"))
        first = await service.list(BrowseRequest(opened["context"], "", None, directories=True))
        # The second page read passes the time limit; the last names wait for the next request.
        assert first["entries"] == [] and first["more"] is True and server.handles
        service.close(opened["context"])
        await service.aclose()

    asyncio.run(run())


def test_page_size_accounting_matches_the_encoded_listing():
    entries = []
    total = sftp._listing_bytes(entries)
    for index in range(50):
        entry = {"name_hex": (b"n" * (index + 1)).hex(), "kind": "file",
                 "size": index * 7919, "mtime_ns": -index * 10**9}
        total += len(sftp.json.dumps(entry)) + (2 if entries else 0)
        entries.append(entry)
        assert total == sftp._listing_bytes(entries)


def test_exact_entry_limit_completes_when_the_next_packet_is_eof(monkeypatch):
    async def run():
        server = MemoryServer()
        server.listings[b"/data"] = [(f"file-{index:04d}".encode(), attrs(stat.S_IFREG | 0o644))
                                     for index in range(2000)]
        session, _, _ = await connect(monkeypatch, server)
        entries = await session.list("/data", "")
        assert len(entries) == 2000 and session.alive and not server.handles
        assert entries[0]["name_hex"] == b"file-0000".hex()
        assert entries[-1]["name_hex"] == b"file-1999".hex()
        await session.aclose()

    asyncio.run(run())


def test_entry_limit_closes_remote_handle_without_returning_a_partial_listing(monkeypatch):
    async def run():
        server = MemoryServer()
        server.listings[b"/data"] = [(f"file-{index}".encode(), attrs(stat.S_IFREG | 0o644))
                                     for index in range(2001)]
        session, _, _ = await connect(monkeypatch, server)
        with pytest.raises(sftp.SftpError, match="listing_limit"):
            await session.list("/data", "")
        assert session.alive and not server.handles
        await session.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("mode,code", [("id", "invalid_response"),
                                      ("type", "invalid_response"),
                                      ("trailing", "invalid_response"),
                                      ("zero", "invalid_response"),
                                      ("oversize", "output_limit")])
def test_frame_id_type_length_and_consumption_are_exact(monkeypatch, mode, code):
    async def run():
        server = MemoryServer()
        session, process, _ = await connect(monkeypatch, server)

        def tamper(kind, response):
            if kind != 7:
                return response
            if mode == "id":
                return response[:5] + number(999) + response[9:]
            if mode == "type":
                return response[:4] + b"\x67" + response[5:]
            if mode == "trailing":
                return number(len(response) - 3) + response[4:] + b"x"
            return number(0 if mode == "zero" else sftp.PACKET_LIMIT + 1)

        server.tamper = tamper
        with pytest.raises(sftp.SftpError, match=code):
            await session.list("/data", "")
        await session.aclose()
        assert process.killed and process.reaped == 1

    asyncio.run(run())


def test_storage_mount_metadata_is_bounded_root_scoped_and_deduplicated(monkeypatch):
    async def run():
        server = MemoryServer()
        server.files[b"/proc/self/mountinfo"] += (
            b"25 1 8:2 / /data/disk\\040one rw - xfs /dev/b rw\n"
            b"26 1 8:2 / /data/bind rw - xfs /dev/b rw\n"
            b"27 1 0:1 / /data/virtual rw - tmpfs tmpfs rw\n"
            b"28 1 8:3 / /outside rw - ext4 /dev/c rw\n"
            b"29 1 8:4 / /data/link rw - ext4 /dev/d rw\n"
            b"30 1 8:5 / /data/file-mount rw - ext4 /dev/e rw\n"
        )
        for path in [b"/data/disk one", b"/data/bind", b"/data/virtual"]:
            server.directories[path] = attrs()
            server.capacity[path] = (1024, 512, 100, 40, 35, 0, 0, 0, 88, 0, 255)
        server.directories[b"/data/link"] = attrs(stat.S_IFLNK | 0o777)
        server.directories[b"/data/file-mount"] = attrs(stat.S_IFREG | 0o644)
        session, _, _ = await connect(monkeypatch, server)
        items, partial = await session.storage("/data")
        assert not partial
        assert [item["path"] for item in items] == ["", "bind"]
        assert items[1]["total"] == 51200
        assert items[1]["available"] == 17920
        requested_paths = [take_string(request[5:])[0] for request in server.requests
                           if request[0] in {7, 11, 3}]
        assert b"/outside" not in requested_paths and b"/data/virtual" not in requested_paths
        assert b"/proc/self/mountinfo" in requested_paths
        assert not server.handles
        await session.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "metadata", [None, b"invalid", b"", b"x" * (sftp.MOUNTINFO_LIMIT + 1)],
    ids=["missing", "malformed", "empty", "oversized"],
)
def test_missing_malformed_or_large_mount_metadata_preserves_root_capacity(monkeypatch, metadata):
    async def run():
        server = MemoryServer()
        if metadata is None:
            server.files.clear()
        else:
            server.files[b"/proc/self/mountinfo"] = metadata
        session, _, _ = await connect(monkeypatch, server)
        items, partial = await session.storage("/data")
        assert partial and items[0]["status"] == "ok"
        assert items[0]["total"] == 409600
        assert await session.list("/data", "folder") == []
        assert session.alive and not server.handles
        await session.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("capacity", [(0, 0, 100, 30, 25, 0, 0, 0, 77, 0, 255),
                                      (4096, 4096, 100, 101, 25, 0, 0, 0, 77, 0, 255),
                                      (4096, 4096, 100, 30, 31, 0, 0, 0, 77, 0, 255),
                                      (4096, 4096, 2**63, 30, 25, 0, 0, 0, 77, 0, 255)])
def test_unavailable_capacity_never_looks_like_zero_percent(monkeypatch, capacity):
    async def run():
        server = MemoryServer()
        server.capacity[b"/data"] = capacity
        session, _, _ = await connect(monkeypatch, server)
        items, partial = await session.storage("/data")
        assert partial and items[0]["status"] == "unavailable"
        assert items[0]["total"] is items[0]["used"] is items[0]["available"] is None
        assert session.alive
        await session.aclose()

    asyncio.run(run())


def test_absent_capacity_extension_does_not_break_directory_browsing(monkeypatch):
    async def run():
        server = MemoryServer()
        server.extensions.clear()
        session, _, _ = await connect(monkeypatch, server)
        with pytest.raises(sftp.SftpError, match="storage_unavailable"):
            await session.storage("/data")
        assert await session.list("/data", "folder") == []
        assert session.alive
        await session.aclose()

    asyncio.run(run())


def test_failed_child_capacity_is_reported_as_unavailable(monkeypatch):
    async def run():
        server = MemoryServer()
        server.files[b"/proc/self/mountinfo"] += b"25 1 8:2 / /data/disk rw - xfs /dev/b rw\n"
        server.directories[b"/data/disk"] = attrs()
        session, _, _ = await connect(monkeypatch, server)
        items, partial = await session.storage("/data")
        assert partial and len(items) == 2
        assert items[1] == {"path": "disk", "filesystem": "xfs", "status": "unavailable",
                            "total": None, "used": None, "available": None}
        assert session.alive
        await session.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("code,expected", [(0, "invalid_response"), (1, "invalid_response"),
                                         (5, "invalid_response"), (6, "connection_lost"),
                                         (7, "connection_lost")])
def test_capacity_fatal_status_does_not_return_a_partial_success(monkeypatch, code, expected):
    async def run():
        server = MemoryServer()
        session, process, _ = await connect(monkeypatch, server)

        def tamper(kind, response):
            request = struct.unpack(">I", response[5:9])[0]
            return status(request, code) if kind == 200 else response

        server.tamper = tamper
        with pytest.raises(sftp.SftpError, match=expected):
            await session.storage("/data")
        await session.aclose()
        assert process.killed and not session.alive

    asyncio.run(run())


def test_cumulative_listing_output_is_limited_across_many_valid_packets(monkeypatch):
    async def run():
        server = MemoryServer()
        server.longname = b"ignored" * 2300
        entries = [(f"file-{index}".encode(), attrs(stat.S_IFREG | 0o644))
                   for index in range(200)]
        server.batches[b"/data"] = [entries[index:index + 10] for index in range(0, 200, 10)]
        session, process, _ = await connect(monkeypatch, server)
        with pytest.raises(sftp.SftpError, match="output_limit"):
            await session.list("/data", "")
        await session.aclose()
        assert process.killed and not session.alive
        assert not any(request[0] == 4 for request in server.requests)

    asyncio.run(run())


@pytest.mark.parametrize("action", ["cancel", "timeout"])
def test_interrupted_metadata_read_does_not_send_a_new_close_request(monkeypatch, action):
    async def run():
        server = MemoryServer()
        server.block_kind = 5
        session, process, _ = await connect(monkeypatch, server)
        if action == "timeout":
            monkeypatch.setattr(sftp, "TIMEOUT_SECONDS", 0.01)
        task = asyncio.create_task(session.read_file("/proc/self/mountinfo", 1024))
        await server.blocked.wait()
        if action == "cancel":
            task.cancel()
        with pytest.raises(asyncio.CancelledError if action == "cancel" else sftp.SftpError):
            await task
        await asyncio.wait_for(session.aclose(), 1)
        assert process.killed and process.reaped == 1
        assert not any(request[0] == 4 for request in server.requests)

    asyncio.run(run())


def test_cancelled_subprocess_creation_still_reaps_the_created_process(monkeypatch):
    async def run():
        process = MemoryProcess(MemoryServer())
        started, release = asyncio.Event(), asyncio.Event()

        async def create(*command, **options):
            started.set()
            await release.wait()
            return process

        monkeypatch.setattr(sftp.asyncio, "create_subprocess_exec", create)
        monkeypatch.setattr(sftp.os, "killpg", process.kill)
        task = asyncio.create_task(sftp.SftpSession.connect(["ssh", "-s", "example", "sftp"]))
        await started.wait()
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert process.killed and process.reaped == 1

    asyncio.run(run())


def test_real_mock_child_is_reaped_with_unread_stdout_after_thread_close():
    async def run():
        # This Python child is a tiny local protocol fixture, not an SSH client.
        script = (
            "import os,sys,time\n"
            "assert len(sys.stdin.buffer.read(9)) == 9\n"
            "os.write(1, bytes.fromhex('000000050200000003'))\n"
            "os.write(1, b'x' * 1048576)\n"
            "time.sleep(60)\n"
        )
        session = await sftp.SftpSession.connect([sys.executable, "-I", "-B", "-S", "-c", script])
        assert os.getpgid(session._process.pid) == session._process.pid
        await asyncio.sleep(0.01)
        await asyncio.to_thread(session.close)
        await asyncio.wait_for(session.aclose(), 2)
        assert session._process.returncode is not None and not session.alive
        assert session._stderr_task.done() and session._cleanup_task.done()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["timeout", "cancel", "busy", "thread-close", "eof"])
def test_interruption_and_concurrent_requests_clean_up_the_persistent_process(monkeypatch, kind):
    async def run():
        server = MemoryServer()
        server.block_kind = 12
        session, process, _ = await connect(monkeypatch, server)
        if kind == "timeout":
            monkeypatch.setattr(sftp, "TIMEOUT_SECONDS", 0.01)
        task = asyncio.create_task(session.list("/data", ""))
        await server.blocked.wait()
        if kind == "busy":
            with pytest.raises(sftp.SftpError, match="busy"):
                await session.list("/data", "folder")
            task.cancel()
        elif kind == "cancel":
            task.cancel()
        elif kind == "thread-close":
            await asyncio.to_thread(session.close)
        elif kind == "eof":
            process.kill()
        expected = asyncio.CancelledError if kind in {"cancel", "busy"} else sftp.SftpError
        with pytest.raises(expected):
            await task
        assert not any(request[0] == 4 for request in server.requests)
        await asyncio.wait_for(session.aclose(), 1)
        assert not session.alive and process.killed and process.reaped == 1

    asyncio.run(run())


def test_stderr_is_bounded_even_while_session_is_idle(monkeypatch):
    async def run():
        session, process, _ = await connect(monkeypatch, MemoryServer())
        process.stderr.feed_data(b"secret" * 3000)
        await asyncio.sleep(0)
        assert not session.alive
        with pytest.raises(sftp.SftpError, match="output_limit") as error:
            await session.list("/data", "")
        assert "secret" not in str(error.value)
        await asyncio.wait_for(session.aclose(), 1)
        assert len(session._stderr) <= sftp.STDERR_LIMIT
        assert process.reaped == 1

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["version", "duplicate-extension", "auth", "subsystem"])
def test_failed_handshake_reaps_process_and_never_exposes_remote_details(monkeypatch, mode):
    async def run():
        server = MemoryServer()
        if mode == "version":
            server.version = 4
        elif mode == "duplicate-extension":
            server.extensions *= 2
        process = MemoryProcess(server)

        async def create(*command, **options):
            if mode in {"auth", "subsystem"}:
                process.stderr.feed_data(b"Permission denied (publickey). PRIVATE SECRET" if mode == "auth"
                                         else b"subsystem request failed on channel 0 PRIVATE SECRET")
                process.returncode = 255
                process.stdout.feed_eof()
                process.stderr.feed_eof()
                process.finished.set()
            return process

        monkeypatch.setattr(sftp.asyncio, "create_subprocess_exec", create)
        monkeypatch.setattr(sftp.os, "killpg", process.kill)
        expected = {"version": "remote_unsupported", "duplicate-extension": "invalid_response",
                    "auth": "authentication", "subsystem": "remote_unsupported"}[mode]
        with pytest.raises(sftp.SftpError, match=expected) as error:
            await sftp.SftpSession.connect(["ssh", "-s", "example", "sftp"])
        assert "PRIVATE" not in str(error.value)
        assert process.reaped == 1

    asyncio.run(run())


def test_download_stream_holds_lease_checks_eof_and_preserves_bounded_chunks(monkeypatch):
    async def run():
        server = ManagementServer()
        content = b"x" * (sftp.TRANSFER_CHUNK * 2 + 17)
        server.add_file(b"/data/file.txt", content)
        session, process, _ = await connect(monkeypatch, server)
        stream = await session.open_download("/data", "file.txt")
        assert stream.size == len(content)
        with pytest.raises(sftp.SftpError, match="busy"):
            await session.list("/data", "")
        chunks = [chunk async for chunk in stream]
        assert b"".join(chunks) == content and all(0 < len(chunk) <= sftp.TRANSFER_CHUNK for chunk in chunks)
        assert not server.handles and not session._busy and session.alive
        assert await stream.read() == b""
        await stream.aclose()
        assert len([request for request in server.requests if request[0] == 8]) == 2
        await session.aclose()
        assert process.reaped == 1
    asyncio.run(run())


def test_empty_download_is_verified_and_releases_handle_before_headers(monkeypatch):
    async def run():
        server = ManagementServer()
        server.add_file(b"/data/empty", b"")
        session, _, _ = await connect(monkeypatch, server)
        stream = await session.open_download("/data", "empty")
        assert stream.size == 0 and not server.handles and not session._busy
        assert await stream.read() == b""
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["oversize", "short", "growing", "changed", "directory", "symlink", "special"])
def test_download_rejects_limits_types_and_changes_without_final_payload(monkeypatch, mode):
    async def run():
        server = ManagementServer()
        if mode == "oversize":
            server.directories[b"/data/file.txt"] = attrs(stat.S_IFREG | 0o644, sftp.TRANSFER_LIMIT + 1)
        elif mode == "short":
            server.files[b"/data/file.txt"] = b"short"
        elif mode == "growing":
            server.files[b"/data/file.txt"] += b"growth"
        elif mode in {"directory", "symlink", "special"}:
            file_type = {"directory": stat.S_IFDIR, "symlink": stat.S_IFLNK, "special": stat.S_IFIFO}[mode]
            server.directories[b"/data/file.txt"] = attrs(file_type | 0o644, 8)
        session, _, _ = await connect(monkeypatch, server)
        if mode in {"oversize", "directory", "symlink", "special"}:
            with pytest.raises(sftp.SftpError, match="transfer_limit" if mode == "oversize" else "file_type"):
                await session.open_download("/data", "file.txt")
            assert not any(request[0] == 3 for request in server.requests)
        else:
            stream = await session.open_download("/data", "file.txt")
            if mode == "changed":
                server.directories[b"/data/file.txt"] = attrs(stat.S_IFREG | 0o644, 8, 124)
            with pytest.raises(sftp.SftpError, match="file_changed"):
                _ = [chunk async for chunk in stream]
            await stream.aclose()
        assert not server.handles and not session._busy and session.alive
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["cancel", "timeout", "close-inflight", "idle"])
def test_download_interruption_discards_channel_without_interleaved_close(monkeypatch, mode):
    async def run():
        server = ManagementServer()
        session, process, _ = await connect(monkeypatch, server)
        stream = await session.open_download("/data", "file.txt")
        if mode == "idle":
            monkeypatch.setattr(sftp, "TIMEOUT_SECONDS", 0.01)
            await asyncio.sleep(0.03)
            with pytest.raises(sftp.SftpError, match="timeout"):
                await stream.read()
        else:
            server.block_kind = 5
            if mode == "timeout":
                monkeypatch.setattr(sftp, "TIMEOUT_SECONDS", 0.01)
            reading = asyncio.create_task(stream.read())
            await server.blocked.wait()
            if mode == "cancel":
                reading.cancel()
            elif mode == "close-inflight":
                await stream.aclose()
            with pytest.raises(asyncio.CancelledError if mode == "cancel" else sftp.SftpError):
                await reading
        await stream.aclose()
        await asyncio.wait_for(session.aclose(), 1)
        assert process.killed and process.reaped == 1 and not session._busy
        assert not any(request[0] == 4 for request in server.requests)
    asyncio.run(run())


@pytest.mark.parametrize("phase", ["lstat", "open", "fstat", "empty-read", "close", "write", "cancel"])
def test_download_preheader_disconnect_uses_fixed_error_and_releases_lease(monkeypatch, phase):
    async def run():
        server = ManagementServer()
        if phase == "empty-read":
            server.add_file(b"/data/file.txt", b"")
        session, process, _ = await connect(monkeypatch, server)
        kinds = {"lstat": 7, "open": 3, "fstat": 8, "empty-read": 5, "close": 4}
        def break_response(kind, response):
            if phase == "close" and kind == 8:
                request = struct.unpack_from(">I", response, 5)[0]
                return frame(105, number(request) + attrs(stat.S_IFREG | 0o644, 8, 124))
            if kind == kinds.get(phase):
                process.stdout.feed_eof()
                return b""
            return response
        server.tamper = break_response
        if phase == "write":
            def broken_write(data):
                raise OSError("PRIVATE LOCAL TRANSPORT DETAIL")
            monkeypatch.setattr(process.stdin, "write", broken_write)
        if phase == "cancel":
            server.block_kind = 8
            opening = asyncio.create_task(session.open_download("/data", "file.txt"))
            await server.blocked.wait()
            opening.cancel()
            with pytest.raises(asyncio.CancelledError):
                await opening
        else:
            with pytest.raises(sftp.SftpError) as error:
                await session.open_download("/data", "file.txt")
            assert error.value.code == "connection_lost"
            assert "PRIVATE" not in str(error.value)
        await asyncio.wait_for(session.aclose(), 1)
        assert process.killed and process.reaped == 1 and not session._busy
        assert sum(request[0] == 4 for request in server.requests) == (1 if phase == "close" else 0)
    asyncio.run(run())


def test_upload_uses_exclusive_private_temp_and_publishes_after_all_bytes(monkeypatch):
    async def run():
        server = ManagementServer()
        server.extensions.append((b"fsync@openssh.com", b"1"))
        session, _, _ = await connect(monkeypatch, server)
        content = b"payload" * 10000
        async def chunks():
            for offset in range(0, len(content), 101):
                yield content[offset:offset + 101]
        publishes = []
        def before_publish():
            assert b"/data/new.bin" not in server.files
            publishes.append(True)
        assert await session.upload("/data", "new.bin", chunks(), before_publish=before_publish) == {"path": "new.bin", "size": len(content)}
        assert server.files[b"/data/new.bin"] == content and publishes == [True]
        temporary, flags, permissions = server.opened[0]
        assert temporary.startswith(b"/data/.sshift-upload-") and flags == 42 and permissions == number(4) + number(0o600)
        assert not any(b".sshift-upload-" in path for path in server.files)
        assert not server.handles and session.alive
        kinds = [request[0] for request in server.requests]
        assert kinds.index(6) < kinds.index(200) < kinds.index(4) < kinds.index(18)
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("operation", ["upload", "mkdir"])
@pytest.mark.parametrize("kind", ["file", "directory", "link", "special", "attributes-absent"])
def test_creation_collisions_reject_before_temp_write_or_upload_consumption(monkeypatch, operation, kind):
    async def run():
        server = ManagementServer()
        target = b"/data/new.bin"
        install_collision(server, target, kind)
        before = (dict(server.directories), dict(server.files), {key: list(value) for key, value in server.listings.items()})
        session, _, _ = await connect(monkeypatch, server)
        consumed = False
        async def chunks():
            nonlocal consumed
            consumed = True
            yield b"replacement"
        with pytest.raises(sftp.SftpError, match="target_exists"):
            if operation == "upload":
                await session.upload("/data", "new.bin", chunks())
            else:
                await session.mkdir("/data", "new.bin")
        assert not consumed
        assert before == (server.directories, server.files, server.listings)
        assert not any(request[0] in {3, 6, 13, 14, 18} for request in server.requests)
        canonical_queries = [take_string(request[5:])[0] for request in server.requests if request[0] == 16]
        assert target not in canonical_queries, "an existing destination is never followed"
        assert not server.handles and session.alive and not session._busy
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["file", "directory", "link", "special", "attributes-absent"])
def test_upload_publish_preflight_rejects_new_collision_and_removes_only_temp(monkeypatch, kind):
    async def run():
        server = ManagementServer()
        session, _, _ = await connect(monkeypatch, server)
        target = b"/data/new.bin"
        collided = False
        def collide_after_temp_close(packet_kind, response):
            nonlocal collided
            if packet_kind == 4 and not collided:
                install_collision(server, target, kind)
                collided = True
            return response
        server.tamper = collide_after_temp_close
        async def chunks():
            yield b"replacement"
        with pytest.raises(sftp.SftpError, match="target_exists"):
            await session.upload("/data", "new.bin", chunks())
        assert collided and target in server.directories
        if kind == "file":
            assert server.files[target] == b"original content"
        elif kind == "directory":
            assert server.files[target + b"/preserved"] == b"nested original"
        assert not any(request[0] == 18 for request in server.requests)
        removed = [take_string(request[5:])[0] for request in server.requests if request[0] == 13]
        assert len(removed) == 1 and removed[0].startswith(b"/data/.sshift-upload-")
        assert not any(b".sshift-upload-" in path for path in server.files)
        assert not server.handles and session.alive and not session._busy
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("operation", ["upload", "mkdir"])
@pytest.mark.parametrize("kind", ["file", "directory", "link", "special", "attributes-absent", "missing"])
def test_creations_reject_final_request_races_without_overwrite_or_retry(monkeypatch, operation, kind):
    async def run():
        target = b"/data/new.bin"
        final_kind = 18 if operation == "upload" else 14
        class CollisionServer(ManagementServer):
            def reply(self, payload):
                if payload[0] == final_kind:
                    if kind == "missing":
                        self.fail_kind = final_kind
                    else:
                        install_collision(self, target, kind)
                return super().reply(payload)
        server = CollisionServer()
        session, _, _ = await connect(monkeypatch, server)
        async def chunks():
            yield b"replacement"
        with pytest.raises(sftp.SftpError, match="operation_failed" if kind == "missing" else "target_exists"):
            if operation == "upload":
                await session.upload("/data", "new.bin", chunks())
            else:
                await session.mkdir("/data", "new.bin")
        assert sum(request[0] == final_kind for request in server.requests) == 1
        assert (target in server.directories) is (kind != "missing")
        final_index = next(index for index, request in enumerate(server.requests) if request[0] == final_kind)
        probes = [take_string(request[5:])[0] for request in server.requests[final_index + 1:] if request[0] == 7]
        assert probes.count(target) == 1, "only a synchronized failure is rechecked, once"
        if kind == "file":
            assert server.files[target] == b"original content"
        elif kind == "directory":
            assert server.files[target + b"/preserved"] == b"nested original"
        assert not any(b".sshift-upload-" in path for path in server.files)
        assert not any(request[0] == 13 and take_string(request[5:])[0] == target for request in server.requests)
        assert not server.handles and session.alive and not session._busy
        await session.aclose()
    asyncio.run(run())


def test_mkdir_creates_private_nested_directory_and_reuses_connection(monkeypatch):
    async def run():
        server = ManagementServer()
        session, _, calls = await connect(monkeypatch, server)
        await session.mkdir("/data", "folder/created")
        assert b"/data/folder/created" in server.directories
        request = next(request for request in server.requests if request[0] == 14)
        path, offset = take_string(request[5:])
        assert path == b"/data/folder/created" and request[5:][offset:] == number(4) + number(0o700)
        assert await session.list("/data", "folder/created") == []
        assert len(calls) == 1 and session.alive and not session._busy
        await session.aclose()
    asyncio.run(run())


def test_empty_upload_publishes_private_file_only_after_authorization(monkeypatch):
    async def run():
        server = ManagementServer()
        session, _, _ = await connect(monkeypatch, server)
        authorized = []
        async def chunks():
            if False:
                yield b""
        def before_publish():
            assert b"/data/empty" not in server.files
            authorized.append(True)
        result = await session.upload("/data", "empty", chunks(), before_publish=before_publish)
        assert result == {"path": "empty", "size": 0} and authorized == [True]
        assert server.files[b"/data/empty"] == b""
        assert struct.unpack_from(">I", server.directories[b"/data/empty"], 20)[0] == stat.S_IFREG | 0o600
        assert not any(request[0] == 6 for request in server.requests)
        assert not server.handles and session.alive and not session._busy
        await session.aclose()
    asyncio.run(run())


def test_management_kind_checks_regular_targets_and_root_without_mutating(monkeypatch):
    async def run():
        server = ManagementServer()
        session, _, _ = await connect(monkeypatch, server)
        assert await session.management_kind("/data", "") == "directory"
        assert await session.management_kind("/data", "folder") == "directory"
        assert await session.management_kind("/data", "file.txt") == "file"
        with pytest.raises(sftp.SftpError, match="file_missing"):
            await session.management_kind("/data", "missing")
        server.directories[b"/data/file.txt"] = attrs(stat.S_IFLNK | 0o777, 8)
        with pytest.raises(sftp.SftpError, match="file_type"):
            await session.management_kind("/data", "file.txt")
        assert not any(request[0] in {3, 6, 10, 13, 14, 15, 18, 200} for request in server.requests)
        assert not server.handles and session.alive
        await session.aclose()
    asyncio.run(run())


def test_upload_overwrite_atomically_replaces_regular_file_and_preserves_mode(monkeypatch):
    async def run():
        server = ManagementServer()
        server.extensions.extend([(b"posix-rename@openssh.com", b"1"), (b"fsync@openssh.com", b"1")])
        server.add_file(b"/data/file.txt", b"original", mode=0o750)
        session, _, _ = await connect(monkeypatch, server)
        content = b"replacement" * 4000
        async def chunks():
            yield content
        checked = []
        def before_publish():
            assert server.files[b"/data/file.txt"] == b"original"
            assert not server.handles
            checked.append(True)
        result = await session.upload("/data", "file.txt", chunks(), overwrite=True, before_publish=before_publish)
        assert result == {"path": "file.txt", "size": len(content)}
        assert server.files[b"/data/file.txt"] == content and checked == [True]
        assert struct.unpack_from(">I", server.directories[b"/data/file.txt"], 20)[0] == stat.S_IFREG | 0o750
        assert not any(b".sshift-upload-" in path for path in server.files)
        assert not any(request[0] in {13, 18} for request in server.requests)
        replacements = [request for request in server.requests if request[0] == 200
                        and take_string(request[5:])[0] == b"posix-rename@openssh.com"]
        assert len(replacements) == 1
        kinds = [request[0] for request in server.requests]
        assert kinds.index(6) < kinds.index(10) < kinds.index(8) < kinds.index(200) < kinds.index(4)
        assert not server.handles and session.alive
        await session.aclose()
    asyncio.run(run())


def test_upload_overwrite_missing_destination_uses_nonreplacing_creation(monkeypatch):
    async def run():
        server = ManagementServer()
        session, _, _ = await connect(monkeypatch, server)
        async def chunks():
            yield b"new bytes"
        await session.upload("/data", "missing", chunks(), overwrite=True)
        assert server.files[b"/data/missing"] == b"new bytes"
        assert sum(request[0] == 18 for request in server.requests) == 1
        assert not any(request[0] in {10, 200} for request in server.requests)
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("extension", [None, b"2"])
def test_upload_overwrite_requires_supported_atomic_rename_before_consuming_content(monkeypatch, extension):
    async def run():
        server = ManagementServer()
        if extension is not None:
            server.extensions.append((b"posix-rename@openssh.com", extension))
        session, _, _ = await connect(monkeypatch, server)
        consumed = []
        async def chunks():
            consumed.append(True)
            yield b"replacement"
        with pytest.raises(sftp.SftpError, match="overwrite_unsupported"):
            await session.upload("/data", "file.txt", chunks(), overwrite=True)
        assert not consumed and server.files[b"/data/file.txt"] == b"contents"
        assert not any(request[0] in {3, 6, 10, 13, 18, 200} for request in server.requests)
        assert session.alive and not session._busy
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["directory", "link", "special", "attributes-absent"])
def test_upload_overwrite_rejects_nonregular_existing_targets_before_writing(monkeypatch, kind):
    async def run():
        server = ManagementServer()
        server.extensions.append((b"posix-rename@openssh.com", b"1"))
        install_collision(server, b"/data/target", kind)
        before = (dict(server.directories), dict(server.files), {key: list(value) for key, value in server.listings.items()})
        session, _, _ = await connect(monkeypatch, server)
        consumed = []
        async def chunks():
            consumed.append(True)
            yield b"replacement"
        with pytest.raises(sftp.SftpError, match="invalid_response" if kind == "attributes-absent" else "file_type"):
            await session.upload("/data", "target", chunks(), overwrite=True)
        assert not consumed and before == (server.directories, server.files, server.listings)
        assert not any(request[0] in {3, 6, 10, 13, 18, 200} for request in server.requests)
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("field", ["size", "permissions", "uid", "gid", "mtime", "missing"])
def test_upload_overwrite_rechecks_original_full_fingerprint_and_preserves_changed_target(monkeypatch, field):
    async def run():
        server = ManagementServer()
        server.extensions.append((b"posix-rename@openssh.com", b"1"))
        session, _, _ = await connect(monkeypatch, server)
        changed = []
        def change_original(kind, response):
            if kind == 4 and not changed:
                changed.append(True)
                if field == "missing":
                    server.forget_entry(b"/data/file.txt")
                else:
                    metadata = bytearray(server.directories[b"/data/file.txt"])
                    offset, format_ = {"size": (4, ">Q"), "permissions": (20, ">I"),
                                       "uid": (12, ">I"), "gid": (16, ">I"), "mtime": (28, ">I")}[field]
                    old = struct.unpack_from(format_, metadata, offset)[0]
                    struct.pack_into(format_, metadata, offset, old + 1)
                    server.directories[b"/data/file.txt"] = bytes(metadata)
            return response
        server.tamper = change_original
        async def chunks():
            yield b"replacement"
        with pytest.raises(sftp.SftpError, match="file_changed"):
            await session.upload("/data", "file.txt", chunks(), overwrite=True)
        assert changed
        assert server.files.get(b"/data/file.txt") == (None if field == "missing" else b"contents")
        assert not any(request[0] == 200 for request in server.requests)
        removed = [take_string(request[5:])[0] for request in server.requests if request[0] == 13]
        assert len(removed) == 1 and removed[0].startswith(b"/data/.sshift-upload-")
        assert not server.handles and session.alive
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["revoked", "mode", "rename", "unsupported"])
def test_upload_overwrite_failure_preserves_original_and_cleans_only_owned_temp(monkeypatch, failure):
    async def run():
        class ReplacementServer(ManagementServer):
            def reply(self, payload):
                if failure == "unsupported" and payload[0] == 200:
                    self.requests.append(payload)
                    return status(struct.unpack(">I", payload[1:5])[0], 8)
                return super().reply(payload)
        server = ReplacementServer()
        server.extensions.append((b"posix-rename@openssh.com", b"1"))
        if failure == "mode":
            server.fail_kind = 10
        elif failure == "rename":
            server.fail_kind = 200
        session, _, _ = await connect(monkeypatch, server)
        async def chunks():
            yield b"replacement"
        def before_publish():
            if failure == "revoked":
                raise sftp.SftpError("folder_edit_required")
        expected = {"revoked": "folder_edit_required", "mode": "operation_failed",
                    "rename": "operation_failed", "unsupported": "overwrite_unsupported"}[failure]
        with pytest.raises(sftp.SftpError, match=expected):
            await session.upload("/data", "file.txt", chunks(), overwrite=True, before_publish=before_publish)
        assert server.files[b"/data/file.txt"] == b"contents"
        removed = [take_string(request[5:])[0] for request in server.requests if request[0] == 13]
        assert len(removed) == 1 and removed[0].startswith(b"/data/.sshift-upload-")
        assert not any(b".sshift-upload-" in path for path in server.files)
        assert not server.handles and session.alive
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["eof", "timeout", "cancel"])
def test_upload_overwrite_lost_atomic_publish_ack_never_probes_or_deletes_final_target(monkeypatch, outcome):
    async def run():
        server = ManagementServer()
        server.extensions.append((b"posix-rename@openssh.com", b"1"))
        session, process, _ = await connect(monkeypatch, server)
        if outcome == "timeout":
            monkeypatch.setattr(sftp, "TIMEOUT_SECONDS", 0.01)
        def lose_ack(kind, response):
            if kind == 200:
                if outcome == "eof":
                    process.stdout.feed_eof()
                server.blocked.set()
                return b""
            return response
        server.tamper = lose_ack
        async def chunks():
            yield b"replacement"
        task = asyncio.create_task(session.upload("/data", "file.txt", chunks(), overwrite=True))
        await server.blocked.wait()
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(sftp.SftpError, match="timeout" if outcome == "timeout" else "connection_lost"):
                await task
        assert server.files[b"/data/file.txt"] == b"replacement"
        assert server.requests[-1][0] == 200
        assert not any(request[0] == 13 for request in server.requests)
        assert not any(b".sshift-upload-" in path for path in server.files)
        assert not session.alive and not session._busy
        await session.aclose()
        assert process.killed and process.reaped == 1
    asyncio.run(run())


def test_upload_exclusive_temp_collision_preserves_existing_temp_and_consumes_no_body(monkeypatch):
    async def run():
        server = ManagementServer()
        monkeypatch.setattr(sftp.secrets, "token_hex", lambda _: "f" * 32)
        temporary = b"/data/.sshift-upload-" + b"f" * 32
        server.add_file(temporary, b"unrelated existing temp")
        session, _, _ = await connect(monkeypatch, server)
        consumed = False
        async def chunks():
            nonlocal consumed
            consumed = True
            yield b"replacement"
        with pytest.raises(sftp.SftpError, match="operation_failed"):
            await session.upload("/data", "new.bin", chunks())
        assert not consumed and server.files[temporary] == b"unrelated existing temp"
        assert b"/data/new.bin" not in server.files
        assert not any(request[0] in {6, 13, 18} for request in server.requests)
        assert not server.handles and session.alive and not session._busy
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("limit", ["source-idle", "total"])
def test_upload_source_stalls_release_lease_without_unsynced_cleanup(monkeypatch, limit):
    async def run():
        server = ManagementServer()
        session, process, _ = await connect(monkeypatch, server)
        monkeypatch.setattr(sftp, "TIMEOUT_SECONDS", 0.01 if limit == "source-idle" else 1)
        monkeypatch.setattr(sftp, "TRANSFER_TIMEOUT", 0.01 if limit == "total" else 1)
        async def chunks():
            yield b"part"
            await asyncio.Future()
        with pytest.raises(sftp.SftpError, match="timeout"):
            await session.upload("/data", "new.bin", chunks())
        assert not session.alive and not session._busy
        assert any(b".sshift-upload-" in path for path in server.files)
        assert b"/data/new.bin" not in server.files
        assert not any(request[0] in {4, 13, 18} for request in server.requests)
        await asyncio.wait_for(session.aclose(), 1)
        assert process.killed and process.reaped == 1
    asyncio.run(run())


@pytest.mark.parametrize("operation", ["upload", "mkdir"])
@pytest.mark.parametrize("boundary", ["root-link", "parent-link", "canonical-escape"])
def test_creation_parent_boundaries_are_checked_before_temp_or_body(monkeypatch, operation, boundary):
    async def run():
        server = ManagementServer()
        if boundary == "canonical-escape":
            server.realpaths[b"/data/folder"] = b"/outside"
        else:
            path = b"/data" if boundary == "root-link" else b"/data/folder"
            server.directories[path] = attrs(stat.S_IFLNK | 0o777)
        session, _, _ = await connect(monkeypatch, server)
        consumed = False
        async def chunks():
            nonlocal consumed
            consumed = True
            yield b"replacement"
        with pytest.raises(sftp.SftpError, match="root_symlink"):
            if operation == "upload":
                await session.upload("/data", "folder/new.bin", chunks())
            else:
                await session.mkdir("/data", "folder/new.bin")
        assert not consumed and not any(request[0] in {3, 6, 13, 14, 18} for request in server.requests)
        assert not server.handles and session.alive and not session._busy
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("operation", ["upload", "mkdir"])
@pytest.mark.parametrize("outcome", ["eof", "timeout", "cancel"])
def test_upload_lost_publish_ack_does_not_delete_final_target_or_retry(monkeypatch, operation, outcome):
    async def run():
        server = ManagementServer()
        session, process, _ = await connect(monkeypatch, server)
        content = b"published bytes"
        final_kind = 18 if operation == "upload" else 14
        if outcome == "timeout":
            monkeypatch.setattr(sftp, "TIMEOUT_SECONDS", 0.01)
        def lose_publish_ack(kind, response):
            if kind == final_kind:
                if outcome == "eof":
                    process.stdout.feed_eof()
                server.blocked.set()
                return b""
            return response
        server.tamper = lose_publish_ack
        async def chunks():
            yield content
        task = asyncio.create_task(session.upload("/data", "new.bin", chunks()) if operation == "upload"
                                   else session.mkdir("/data", "new.bin"))
        await server.blocked.wait()
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(sftp.SftpError, match="timeout" if outcome == "timeout" else "connection_lost"):
                await task
        if operation == "upload":
            assert server.files[b"/data/new.bin"] == content
        else:
            assert b"/data/new.bin" in server.directories
        assert not any(b".sshift-upload-" in path for path in server.files)
        assert sum(request[0] == final_kind for request in server.requests) == 1
        assert server.requests[-1][0] == final_kind, "unknown acknowledgments never cause a probe or retry"
        assert not any(request[0] == 13 for request in server.requests)
        assert not session.alive and not session._busy
        await session.aclose()
        assert process.killed and process.reaped == 1
    asyncio.run(run())


@pytest.mark.parametrize("operation", ["upload", "move", "rename"])
@pytest.mark.parametrize("field", ["permissions", "uid", "gid", "mtime"])
def test_management_rechecks_full_target_fingerprint_before_publish(monkeypatch, operation, field):
    async def run():
        server = ManagementServer()
        session, _, _ = await connect(monkeypatch, server)
        changed = False
        publishes = []
        def change_target(kind, response):
            nonlocal changed
            source = server.opened[0][0] if operation == "upload" and server.opened else b"/data/file.txt"
            request_path = take_string(server.requests[-1][5:])[0] if kind == 7 else None
            should_change = kind == 4 if operation == "upload" else kind == 7 and request_path == b"/data/new.bin"
            if should_change and not changed:
                metadata = bytearray(server.directories[source])
                offset = {"uid": 12, "gid": 16, "permissions": 20, "mtime": 28}[field]
                previous = struct.unpack_from(">I", metadata, offset)[0]
                struct.pack_into(">I", metadata, offset, previous + 1)
                server.directories[source] = bytes(metadata)
                changed = True
            return response
        server.tamper = change_target
        async def chunks():
            yield b"new content"
        with pytest.raises(sftp.SftpError, match="file_changed"):
            if operation == "upload":
                await session.upload("/data", "new.bin", chunks(), before_publish=lambda: publishes.append(True))
            else:
                await getattr(session, operation)("/data", "file.txt", "new.bin")
        assert changed and not publishes
        assert not any(request[0] == 18 for request in server.requests)
        assert server.files[b"/data/file.txt"] == b"contents" and b"/data/new.bin" not in server.files
        assert not any(b".sshift-upload-" in path for path in server.files)
        assert not server.handles and session.alive and not session._busy
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["exists", "limit", "publish-failure", "publish-probe-permission", "publish-probe-disconnect", "revoked", "cancel"])
def test_upload_never_overwrites_or_publishes_failed_content(monkeypatch, mode):
    async def run():
        server = ManagementServer()
        session, process, _ = await connect(monkeypatch, server)
        if mode == "exists":
            server.add_file(b"/data/new.bin", b"original")
        elif mode == "limit":
            monkeypatch.setattr(sftp, "TRANSFER_LIMIT", 2)
        elif mode.startswith("publish-"):
            server.fail_kind = 18
        elif mode == "cancel":
            server.block_kind = 6
        if mode.startswith("publish-probe-"):
            reply = server.reply
            failed = False
            def inconclusive_probe(payload):
                nonlocal failed
                if payload[0] == 18:
                    failed = True
                elif failed and payload[0] == 7:
                    server.requests.append(payload)
                    if mode == "publish-probe-disconnect":
                        process.stdout.feed_eof()
                        return b""
                    return status(struct.unpack_from(">I", payload, 1)[0], 3)
                return reply(payload)
            server.reply = inconclusive_probe
        async def chunks():
            yield b"new content" * 4000
        def before_publish():
            if mode == "revoked":
                raise sftp.SftpError("operation_failed")
        if mode == "cancel":
            uploading = asyncio.create_task(session.upload("/data", "new.bin", chunks()))
            await server.blocked.wait()
            uploading.cancel()
            with pytest.raises(asyncio.CancelledError):
                await uploading
            assert not any(request[0] in {4, 13, 18} for request in server.requests)
            assert any(b".sshift-upload-" in path for path in server.files), "interrupted temporary content remains distinguishable"
        else:
            expected = "operation_failed" if mode.startswith("publish-") else {"exists": "target_exists", "limit": "transfer_limit", "revoked": "operation_failed"}[mode]
            with pytest.raises(sftp.SftpError, match=expected):
                await session.upload("/data", "new.bin", chunks(), before_publish=before_publish)
            assert server.files.get(b"/data/new.bin") == (b"original" if mode == "exists" else None)
            inconclusive = mode.startswith("publish-probe-")
            assert any(b".sshift-upload-" in path for path in server.files) is inconclusive
            assert not server.handles and session.alive is (not inconclusive)
            if inconclusive:
                assert server.requests[-1][0] == 7 and not any(request[0] == 13 for request in server.requests)
        await session.aclose()
        assert process.reaped == 1
    asyncio.run(run())


def test_management_mkdir_rename_move_and_recursive_delete_are_root_scoped(monkeypatch):
    async def run():
        server = ManagementServer()
        session, _, _ = await connect(monkeypatch, server)
        await session.mkdir("/data", "created")
        server.add_file(b"/data/created/item", b"owned")
        await session.rename("/data", "created", "renamed")
        assert server.files[b"/data/renamed/item"] == b"owned"
        await session.move("/data", "renamed/item", "moved")
        assert server.files[b"/data/moved"] == b"owned"
        await session.remove("/data", "renamed")
        server.add_directory(b"/data/nested")
        server.add_directory(b"/data/nested/child")
        server.add_file(b"/data/nested/child/file", b"keep until deletion")
        with pytest.raises(sftp.SftpError, match="directory_not_empty"):
            await session.remove("/data", "nested")
        assert b"/data/nested/child/file" in server.files
        await session.remove("/data", "nested", recursive=True)
        removed = [take_string(request[5:])[0] for request in server.requests if request[0] in {13, 15}]
        assert removed[-3:] == [b"/data/nested/child/file", b"/data/nested/child", b"/data/nested"]
        assert b"/data/nested" not in server.directories and server.files[b"/data/file.txt"] == b"contents"
        assert not server.handles and session.alive
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["directory", "file"])
def test_move_authorizes_actual_source_kind_before_any_rename(monkeypatch, kind):
    async def run():
        server = ManagementServer()
        if kind == "directory":
            server.add_directory(b"/data/selected")
            server.add_file(b"/data/selected/item", b"protected")
        else:
            server.add_file(b"/data/selected", b"protected")
        session, _, _ = await connect(monkeypatch, server)
        checked = []
        def authorize_source(actual_kind):
            checked.append(actual_kind)
            raise sftp.SftpError("management_blocked")
        with pytest.raises(sftp.SftpError, match="management_blocked"):
            await session.move("/data", "selected", "moved", authorize_source=authorize_source)
        assert checked == [kind]
        assert b"/data/selected" in server.directories and b"/data/moved" not in server.directories
        assert server.files[b"/data/selected/item" if kind == "directory" else b"/data/selected"] == b"protected"
        assert not any(request[0] == 18 for request in server.requests)
        assert not server.handles and session.alive
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["directory", "file"])
def test_move_rechecks_live_authorization_immediately_before_rename(monkeypatch, kind):
    async def run():
        server = ManagementServer()
        if kind == "directory":
            server.add_directory(b"/data/selected")
            server.add_file(b"/data/selected/item", b"protected")
        else:
            server.add_file(b"/data/selected", b"protected")
        session, _, _ = await connect(monkeypatch, server)
        editable = True
        checked = []
        def revoke_during_target_probe(packet_kind, response):
            nonlocal editable
            if packet_kind == 7 and take_string(server.requests[-1][5:])[0] == b"/data/moved":
                editable = False
            return response
        server.tamper = revoke_during_target_probe
        def authorize_source(actual_kind):
            checked.append(actual_kind)
            if not editable:
                raise sftp.SftpError("management_blocked")
        with pytest.raises(sftp.SftpError, match="management_blocked"):
            await session.move("/data", "selected", "moved", authorize_source=authorize_source)
        assert checked == [kind, kind]
        assert b"/data/selected" in server.directories and b"/data/moved" not in server.directories
        assert server.files[b"/data/selected/item" if kind == "directory" else b"/data/selected"] == b"protected"
        assert not any(request[0] == 18 for request in server.requests)
        assert not server.handles and session.alive
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["entry-limit", "depth-limit", "link", "special", "unsafe", "partial"])
def test_recursive_delete_preflights_limits_and_reports_partial_completion(monkeypatch, mode):
    async def run():
        server = ManagementServer()
        server.add_directory(b"/data/selected")
        server.add_directory(b"/data/selected/child")
        server.add_file(b"/data/selected/child/file", b"protected")
        if mode == "entry-limit":
            monkeypatch.setattr(sftp, "DELETE_ENTRY_LIMIT", 1)
        elif mode == "depth-limit":
            monkeypatch.setattr(sftp, "DELETE_DEPTH_LIMIT", 0)
        elif mode in {"link", "special"}:
            kind = stat.S_IFLNK if mode == "link" else stat.S_IFIFO
            server.directories[b"/data/selected/child/file"] = attrs(kind | 0o644, 9)
        elif mode == "unsafe":
            server.listings[b"/data/selected/child"] = [(b"\xff", attrs(stat.S_IFREG | 0o644, 9))]
        elif mode == "partial":
            server.fail_kind = 15
        session, _, _ = await connect(monkeypatch, server)
        expected = "delete_partial" if mode == "partial" else ("delete_limit" if "limit" in mode else "file_type")
        with pytest.raises(sftp.SftpError, match=expected):
            await session.remove("/data", "selected", recursive=True)
        if mode != "partial":
            assert not any(request[0] in {13, 15} for request in server.requests), "preflight errors never delete any contents"
            assert server.files[b"/data/selected/child/file"] == b"protected"
        else:
            assert b"/data/selected/child/file" not in server.files and b"/data/selected" in server.directories
        assert not server.handles and session.alive
        await session.aclose()
    asyncio.run(run())


def test_recursive_delete_requires_every_directory_grant_before_any_removal(monkeypatch):
    async def run():
        server = ManagementServer()
        server.add_directory(b"/data/selected")
        server.add_file(b"/data/selected/top", b"first traversed file")
        server.add_directory(b"/data/selected/child")
        server.add_file(b"/data/selected/child/item", b"protected")
        session, _, _ = await connect(monkeypatch, server)
        checked = []
        def authorize_directory(path):
            checked.append(path)
            if path != "selected":
                raise sftp.SftpError("folder_edit_required")
        with pytest.raises(sftp.SftpError, match="folder_edit_required"):
            await session.remove("/data", "selected", recursive=True, authorize_directory=authorize_directory)
        assert checked == ["selected", "selected/child"]
        assert not any(request[0] in {13, 15} for request in server.requests)
        assert server.files[b"/data/selected/top"] == b"first traversed file"
        assert server.files[b"/data/selected/child/item"] == b"protected"
        assert not server.handles and session.alive
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("revoked", ["first-write", "later-write", None])
def test_recursive_delete_rechecks_live_folder_grants_before_each_removal(monkeypatch, revoked):
    async def run():
        server = ManagementServer()
        server.add_directory(b"/data/selected")
        server.add_directory(b"/data/selected/child")
        server.add_file(b"/data/selected/child/first", b"first")
        server.add_file(b"/data/selected/child/second", b"second")
        session, _, _ = await connect(monkeypatch, server)
        checked = []
        def authorize_directory(path):
            checked.append(path)
            if len(checked) == (3 if revoked == "first-write" else 4 if revoked == "later-write" else -1):
                raise sftp.SftpError("folder_edit_required")
        if revoked is None:
            await session.remove("/data", "selected", recursive=True, authorize_directory=authorize_directory)
            assert b"/data/selected" not in server.directories
            assert checked == ["selected", "selected/child", "selected/child", "selected/child", "selected/child", "selected"]
        else:
            expected = "folder_edit_required" if revoked == "first-write" else "delete_partial"
            with pytest.raises(sftp.SftpError, match=expected):
                await session.remove("/data", "selected", recursive=True, authorize_directory=authorize_directory)
            removed = [request for request in server.requests if request[0] in {13, 15}]
            assert len(removed) == (0 if revoked == "first-write" else 1)
            assert server.files[b"/data/selected/child/second"] == b"second"
        assert not server.handles and session.alive
        await session.aclose()
    asyncio.run(run())


def test_file_delete_checks_its_exact_parent_grant_before_removal(monkeypatch):
    async def run():
        server = ManagementServer()
        session, _, _ = await connect(monkeypatch, server)
        checked = []
        def authorize_directory(path):
            checked.append(path)
            raise sftp.SftpError("folder_edit_required")
        with pytest.raises(sftp.SftpError, match="folder_edit_required"):
            await session.remove("/data", "file.txt", authorize_directory=authorize_directory)
        assert checked == [""] and server.files[b"/data/file.txt"] == b"contents"
        assert not any(request[0] in {13, 15} for request in server.requests)
        await session.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("path", ["", "../outside", "/outside", "a//b", "a/../b", "a\x00", "a\u202e", "x" * 256])
def test_management_invalid_paths_never_send_remote_requests(monkeypatch, path):
    async def run():
        server = ManagementServer()
        session, _, _ = await connect(monkeypatch, server)
        initial = len(server.requests)
        async def chunks():
            yield b"ignored"
        for operation in [session.open_download("/data", path), session.upload("/data", path, chunks()),
                          session.mkdir("/data", path), session.remove("/data", path),
                          session.move("/data", path, "target")]:
            with pytest.raises(sftp.SftpError, match="invalid_path"):
                await operation
        assert len(server.requests) == initial
        with pytest.raises(sftp.SftpError, match="invalid_path"):
            await session.move("/data", "folder", "folder/nested")
        assert len(server.requests) == initial
        await session.aclose()
    asyncio.run(run())
