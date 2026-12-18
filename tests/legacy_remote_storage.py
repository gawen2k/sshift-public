"""Read filesystem capacity through directory descriptors inside the approved root."""

STORAGE_SCRIPT = r'''import errno
import json
import os
import re
import sys
import unicodedata

VIRTUAL = {b"proc", b"sysfs", b"devtmpfs", b"devpts", b"tmpfs", b"cgroup",
           b"cgroup2", b"securityfs", b"debugfs", b"tracefs", b"pstore",
           b"configfs", b"mqueue", b"hugetlbfs", b"fusectl", b"autofs",
           b"binfmt_misc", b"rpc_pipefs", b"nsfs"}

def unescape(value):
    return re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), value)

def open_parts(base, parts):
    fd = os.dup(base)
    try:
        for part in parts:
            child = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise

def capacity(fd, path, filesystem):
    item = {"path_hex": path.hex(), "filesystem": filesystem,
            "status": "unavailable", "total": None, "used": None, "available": None}
    try:
        info = os.fstatvfs(fd)
        unit = info.f_frsize or info.f_bsize
        total, free, available = (value * unit for value in
                                  (info.f_blocks, info.f_bfree, info.f_bavail))
        if total > 0 and 0 <= available <= free <= total:
            item.update(status="ok", total=total, used=total-free, available=available)
    except OSError:
        pass
    return item

def main():
    if (sys.version_info < (3, 8) or not sys.platform.startswith("linux")
            or not all(hasattr(os, name) for name in
                       ("O_PATH", "O_DIRECTORY", "O_NOFOLLOW", "fstatvfs"))
            or os.open not in os.supports_dir_fd):
        return 45
    root = bytes.fromhex(sys.argv[1])
    parts = root[1:].split(b"/") if root != b"/" else []
    if (not root.startswith(b"/") or len(root) > 1024 or b"\0" in root
            or any(part in (b"", b".", b"..") for part in parts)):
        return 43
    base = os.open(b"/", os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        root_fd = open_parts(base, parts)
    finally:
        os.close(base)
    try:
        mounts, partial = [], False
        # Mount metadata only; never walk other directories or read file contents.
        try:
            with open("/proc/self/mountinfo", "rb") as stream:
                data = stream.read(1048577)
            if len(data) > 1048576 or len(data.splitlines()) > 4096:
                raise ValueError("Mount metadata limit")
            for line in data.splitlines():
                before, after = line.split(b" - ", 1)
                fields, tail = before.split(), after.split()
                mount = unescape(fields[4])
                if (not mount.startswith(b"/") or b"\0" in mount
                        or any(p in (b"", b".", b"..") for p in mount[1:].split(b"/"))):
                    if mount != b"/":
                        raise ValueError("Invalid mount path")
                mounts.append((mount, tail[0], fields[2]))
        except (OSError, ValueError, IndexError):
            mounts, partial = [], True
        root_device = os.fstat(root_fd).st_dev
        root_id = (str(os.major(root_device)) + ":" + str(os.minor(root_device))).encode()
        covering = [m for m in mounts if m[2] == root_id and
                    (m[0] == root or root.startswith(m[0].rstrip(b"/") + b"/"))]
        filesystem = max(covering, key=lambda m: len(m[0]))[1] if covering else b""
        items = [capacity(root_fd, b"", filesystem.decode("ascii", "replace"))]
        seen = {root_device}
        prefix = root.rstrip(b"/") + b"/"
        for mount, filesystem, device_id in sorted(mounts):
            if filesystem in VIRTUAL or not mount.startswith(prefix) or mount == root:
                continue
            relative = mount[len(prefix):]
            try:
                value = relative.decode("utf-8")
                if len(relative) > 1024 or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"}
                                               for c in value):
                    raise ValueError("Unsafe mount name")
                fd = open_parts(root_fd, relative.split(b"/"))
            except OSError as error:
                # File mounts and symlinks are not navigable storage directories.
                if error.errno not in (errno.ENOTDIR, errno.ELOOP):
                    partial = True
                continue
            except (ValueError, UnicodeError):
                partial = True
                continue
            try:
                device = os.fstat(fd).st_dev
                opened_id = (str(os.major(device)) + ":" + str(os.minor(device))).encode()
                if opened_id != device_id:
                    partial = True
                    continue
                if device in seen:
                    continue
                if len(items) >= 128:
                    partial = True
                    break
                seen.add(device)
                items.append(capacity(fd, relative, filesystem.decode("ascii", "replace")))
            finally:
                os.close(fd)
        partial = partial or any(item["status"] != "ok" for item in items)
        payload = json.dumps({"version": 1, "storages": items, "partial": partial},
                             separators=(",", ":")).encode("ascii")
        if len(payload) > 262144:
            return 48
        sys.stdout.buffer.write(b"SSHIFT_STORAGE_V1\0" + payload + b"\0")
        return 0
    finally:
        os.close(root_fd)

try:
    code = main()
except OSError as error:
    code = (42 if error.errno in (errno.EACCES, errno.EPERM)
            else 41 if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ESTALE)
            else 44 if error.errno == errno.ELOOP else 48)
except (ValueError, UnicodeError, NotImplementedError):
    code = 48
sys.exit(code)
'''
