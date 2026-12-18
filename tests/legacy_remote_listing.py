"""A self-contained, read-only Linux probe sent over SSH, never installed remotely."""

# Keep this script compatible with Python 3.8+. -I -B -S excludes user imports,
# bytecode writes and site hooks. Paths travel as hex, independent of SSH locale.
# Directory descriptors pin each chosen object; later traversal is relative to
# these descriptors, so replacing an ancestor with a symlink cannot redirect it.
LIST_SCRIPT = r'''import errno
import json
import os
import stat
import sys

LIMIT = 2000
OUTPUT_LIMIT = 2097152

def main():
    if (sys.version_info < (3, 8) or not sys.platform.startswith("linux")
            or not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY")
            or not hasattr(os, "O_PATH")
            or os.open not in os.supports_dir_fd or os.stat not in os.supports_dir_fd
            or os.stat not in os.supports_follow_symlinks
            or os.scandir not in os.supports_fd):
        return 45
    root = bytes.fromhex(sys.argv[1])
    path = bytes.fromhex(sys.argv[2])
    if (not root.startswith(b"/") or len(root) > 1024 or len(path) > 1024
            or b"\0" in root or b"\0" in path or path.startswith(b"/")):
        return 43
    parts = root[1:].split(b"/") if root != b"/" else []
    parts += path.split(b"/") if path else []
    if any(part in (b"", b".", b"..") for part in parts):
        return 43
    fd = os.open(b"/", os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts:
            try:
                child = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):
                    try:
                        if stat.S_ISLNK(os.stat(part, dir_fd=fd, follow_symlinks=False).st_mode):
                            return 44
                    except OSError:
                        pass
                raise
            os.close(fd)
            fd = child
        readable = os.open(b".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        os.close(fd)
        fd = readable
        entries = []
        with os.scandir(fd) as listing:
            for entry in listing:
                if len(entries) == LIMIT:
                    return 47
                name = os.fsencode(entry.name)
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    return 46
                mode = info.st_mode
                kind = ("directory" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode)
                        else "symlink" if stat.S_ISLNK(mode) else "special")
                entries.append({"name_hex": name.hex(), "kind": kind,
                                "size": info.st_size, "mtime_ns": info.st_mtime_ns})
        payload = json.dumps({"version": 1, "entries": entries}, separators=(",", ":"))
        encoded = b"SSHIFT_LIST_V1\0" + payload.encode("ascii") + b"\0"
        if len(encoded) > OUTPUT_LIMIT:
            return 47
        sys.stdout.buffer.write(encoded)
        return 0
    finally:
        os.close(fd)

try:
    code = main()
except OSError as error:
    code = (42 if error.errno in (errno.EACCES, errno.EPERM)
            else 41 if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ESTALE) else 43)
except (ValueError, UnicodeError, NotImplementedError):
    code = 43
sys.exit(code)
'''
