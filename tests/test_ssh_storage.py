"""Storage metadata and directory boundaries, with temporary folders and mock SSH."""

import asyncio
import json
import os
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest
from legacy_probe_support import storage_command
from legacy_remote_storage import STORAGE_SCRIPT
from sftp_support import SessionFactory

from sshift.ssh_browser import CONTEXT_TTL, BrowserError, BrowserService
from sshift.ssh_diagnostics import CommandResult, ConnectionRequest
from sshift.ssh_storage import parse_storage


def payload(items=None, partial=False):
    return b"SSHIFT_STORAGE_V1\0" + json.dumps({
        "version": 1, "storages": items if items is not None else [item()], "partial": partial,
    }).encode() + b"\0"


def item(path="", **changes):
    return {"path_hex": path.encode().hex(), "filesystem": "ext4", "status": "ok",
            "total": 1000, "used": 600, "available": 350, **changes}


def probe(root, hook=""):
    return subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c", hook + STORAGE_SCRIPT,
         str(root).encode().hex()], capture_output=True, timeout=5,
    )


def mount_hook(root, records, extra=""):
    device = root.stat().st_dev
    major_minor = f"{os.major(device)}:{os.minor(device)}"
    lines = [f"1 0 {major_minor} / / rw - ext4 test-root rw", *records]
    mountinfo = ("\n".join(lines) + "\n").encode()
    return f'''import builtins, io, os
from types import SimpleNamespace
original_open = builtins.open
def fake_open(path, *args, **kwargs):
    if path == "/proc/self/mountinfo":
        return io.BytesIO({mountinfo!r})
    return original_open(path, *args, **kwargs)
builtins.open = fake_open
original_fstatvfs = os.fstatvfs
os.fstatvfs = lambda fd: SimpleNamespace(f_frsize=10, f_bsize=10, f_blocks=100,
                                        f_bfree=40, f_bavail=35)
''' + extra


def test_capacity_reads_real_statvfs_through_temporary_directory_descriptor(tmp_path):
    hook = mount_hook(tmp_path, [], "os.fstatvfs = original_fstatvfs\n")
    result = probe(tmp_path, hook)
    assert result.returncode == 0, result.stderr
    storages, partial = parse_storage(result.stdout)
    assert not partial and len(storages) == 1
    assert storages[0]["status"] == "ok" and storages[0]["total"] > 0


def test_mount_replacement_does_not_report_stale_filesystem_metadata(tmp_path):
    (tmp_path / "data").mkdir()
    hook = mount_hook(tmp_path, [f"2 1 8:2 / {tmp_path}/data rw - xfs old rw"], '''original_fstat = os.fstat
def changed_fstat(fd):
    if os.readlink("/proc/self/fd/" + str(fd)).endswith("/data"):
        return SimpleNamespace(st_dev=os.makedev(8, 3))
    return original_fstat(fd)
os.fstat = changed_fstat
''')
    result = probe(tmp_path, hook)
    assert result.returncode == 0, result.stderr
    storages, partial = parse_storage(result.stdout)
    assert partial and [storage["path"] for storage in storages] == [""]


def test_capacity_uses_available_blocks_and_deduplicates_bind_mounts(tmp_path):
    root = tmp_path / "scope"
    root.mkdir()
    (root / "data").mkdir()
    (root / "bind").mkdir()
    (root / "cache").mkdir()
    outside = tmp_path / "private"
    outside.mkdir()
    info = [f"2 1 8:2 / {root}/data rw - xfs disk-data rw",
            f"3 1 8:2 / {root}/bind rw - xfs disk-data rw",
            f"4 1 8:3 / {root}/cache rw - tmpfs tmpfs rw",
            f"5 1 8:4 / {outside} rw - ext4 outside-secret rw"]
    hook = mount_hook(root, info, '''original_fstat = os.fstat
def fake_fstat(fd):
    path = os.readlink("/proc/self/fd/" + str(fd))
    if path.endswith(("/data", "/bind")):
        return SimpleNamespace(st_dev=os.makedev(8, 2))
    return original_fstat(fd)
os.fstat = fake_fstat
''')
    result = probe(root, hook)
    assert result.returncode == 0, result.stderr
    storages, partial = parse_storage(result.stdout)
    assert len(storages) == 2 and not partial
    assert storages[0] == {"path": "", "filesystem": "ext4", "status": "ok",
                           "total": 1000, "used": 600, "available": 350}
    assert storages[1]["path"] == "bind"
    assert b"outside-secret" not in result.stdout and b"cache" not in result.stdout
    assert list(root.iterdir()) and not list(root.rglob("__pycache__"))


def test_mount_paths_with_spaces_are_decoded_and_links_never_followed(tmp_path):
    root = tmp_path / "scope"
    root.mkdir()
    (root / "data space").mkdir()
    (root / "escape").symlink_to(tmp_path, target_is_directory=True)
    encoded = str(root / "data space").replace(" ", r"\040")
    info = [f"2 1 8:2 / {encoded} rw - xfs data rw",
            f"3 1 8:3 / {root}/escape rw - ext4 outside rw"]
    hook = mount_hook(root, info, '''original_fstat = os.fstat
def fake_fstat(fd):
    if os.readlink("/proc/self/fd/" + str(fd)).endswith("/data space"):
        return SimpleNamespace(st_dev=os.makedev(8, 2))
    return original_fstat(fd)
os.fstat = fake_fstat
''')
    result = probe(root, hook)
    assert result.returncode == 0
    storages, _ = parse_storage(result.stdout)
    assert [storage["path"] for storage in storages] == ["", "data space"]
    assert probe(root / "escape", hook).returncode != 0


def test_unavailable_capacity_is_not_reported_as_zero_and_root_survives_bad_mountinfo(tmp_path):
    hook = mount_hook(tmp_path, []) + '''def unavailable(fd):
    raise PermissionError()
os.fstatvfs = unavailable
'''
    storages, partial = parse_storage(probe(tmp_path, hook).stdout)
    assert partial and storages[0]["status"] == "unavailable"
    assert storages[0]["total"] is None and storages[0]["available"] is None
    hook = mount_hook(tmp_path, ["malformed metadata"])
    storages, partial = parse_storage(probe(tmp_path, hook).stdout)
    assert partial and storages[0]["total"] == 1000


def test_root_descriptor_survives_ancestor_replacement(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    hook = mount_hook(root, []) + f'''original_fstat = os.fstat
changed = False
def replaced_fstat(fd):
    global changed
    if not changed:
        changed = True
        os.rename({str(root)!r}, {str(tmp_path / 'moved')!r})
        os.symlink({str(outside)!r}, {str(root)!r})
    return original_fstat(fd)
os.fstat = replaced_fstat
'''
    assert probe(root, hook).returncode == 0


@pytest.mark.parametrize("bad", [
    item(path="../escape"), item(path="/escape"), item(path="a//b"), item(path="a\n"),
    item(path_hex="zz"), item(filesystem="<script>"), item(total=True), item(total=0),
    item(total=2**63), item(used=-1), item(used=800), item(available=float("nan")),
    item(status="unavailable"), {**item(), "extra": "secret"},
])
def test_untrusted_storage_values_are_rejected(bad):
    with pytest.raises(ValueError, match="Invalid storage response"):
        parse_storage(payload([bad]))


@pytest.mark.parametrize("bad", [
    b"banner" + payload(), payload() + b"extra", payload([]), payload([item(), item()]),
    payload([item("not-root")]), b'SSHIFT_STORAGE_V1\0{"version":1,"version":1}\0',
    b"SSHIFT_STORAGE_V1\0" + b"[" * 3000 + b"\0",
])
def test_storage_protocol_is_bounded_and_exact(bad):
    with pytest.raises(ValueError):
        parse_storage(bad)


def test_storage_context_binding_expiry_and_failure_preserve_listing():
    async def scenario():
        now = [0.0]
        listing = CommandResult(0, b'SSHIFT_LIST_V1\0{"version":1,"entries":[]}\0', b"")
        runner = AsyncMock(return_value=listing)
        service = BrowserService(SessionFactory(runner), clock=lambda: now[0])
        opened = await service.open(ConnectionRequest("oci", "/srv/project"))
        runner.return_value = CommandResult(0, payload(), b"")
        result = await service.storage(opened["context"])
        assert result["root"] == "/srv/project" and result["storages"][0]["used"] == 600
        assert "StrictHostKeyChecking=yes" in runner.call_args.args[0]
        assert "/srv/project".encode().hex() in runner.call_args.args[0][-1]
        runner.return_value = CommandResult(48, b"", b"secret")
        with pytest.raises(BrowserError) as error:
            await service.storage(opened["context"])
        assert error.value.code == "storage_unavailable"
        runner.return_value = listing
        from sshift.ssh_browser import BrowseRequest
        assert (await service.list(BrowseRequest(opened["context"], "")))["entries"] == []
        now[0] += CONTEXT_TTL
        calls = runner.await_count
        with pytest.raises(BrowserError) as error:
            await service.storage(opened["context"])
        assert error.value.code == "context_expired" and runner.await_count == calls
    asyncio.run(scenario())


def test_storage_command_quotes_root_without_shell_execution(tmp_path):
    root = tmp_path / "' ; $(touch injected)"
    root.mkdir()
    command = storage_command(ConnectionRequest("oci", str(root)))
    assert command[-2] == "oci" and str(root) not in command[-1]
    assert "StrictHostKeyChecking=yes" in command
