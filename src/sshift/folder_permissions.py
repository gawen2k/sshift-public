"""Exact-directory edit grants, owned by SSHIFT rather than the remote filesystem."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

from sshift.management import ManagementError
from sshift.web_store import WebStore, private_path

PERMISSION_LIMIT = 2000
SCHEMA = """CREATE TABLE IF NOT EXISTS folder_permissions (
 scope TEXT NOT NULL, path TEXT NOT NULL, PRIMARY KEY (scope,path)
)"""


class Permissions(Protocol):
    def get(self, scope: str) -> set[str]: ...
    def set(self, scope: str, path: str, enabled: bool) -> None: ...
    def relocate(self, scope: str, source: str, destination: str | None) -> None: ...


def _relocated(paths: set[str], source: str, destination: str | None) -> set[str]:
    affected = {path for path in paths if path == source or path.startswith(source + "/")}
    result = paths - affected
    if destination is not None:
        # A stale grant at the previously absent destination must not become inherited.
        result = {path for path in result
                  if path != destination and not path.startswith(destination + "/")}
        result.update(destination + path[len(source):] for path in affected)
    return result


class MemoryPermissions:
    def __init__(self) -> None:
        self.grants: dict[str, set[str]] = {}

    def get(self, scope: str) -> set[str]:
        return set(self.grants.get(scope, ()))

    def set(self, scope: str, path: str, enabled: bool) -> None:
        paths = self.get(scope)
        if enabled:
            if path not in paths and len(paths) >= PERMISSION_LIMIT:
                raise ManagementError("permission_limit", "편집 권한 폴더가 너무 많습니다.", 422)
            paths.add(path)
        else:
            paths.discard(path)
        self.grants[scope] = paths

    def relocate(self, scope: str, source: str, destination: str | None) -> None:
        self.grants[scope] = _relocated(self.get(scope), source, destination)


class DatabasePermissions:
    @contextmanager
    def database(self, *, write: bool) -> Iterator[sqlite3.Connection | None]:
        raise NotImplementedError
        yield  # pragma: no cover

    def get(self, scope: str) -> set[str]:
        with self.database(write=False) as db:
            if db is None:
                return set()
            rows = db.execute("SELECT path FROM folder_permissions WHERE scope=? LIMIT ?",
                              (scope, PERMISSION_LIMIT + 1)).fetchall()
            if len(rows) > PERMISSION_LIMIT:
                raise ManagementError("permission_store", "편집 권한 저장 상태를 확인하세요.", 503)
            return {row[0] for row in rows}

    def set(self, scope: str, path: str, enabled: bool) -> None:
        with self.database(write=True) as db:
            assert db is not None
            if enabled:
                count = db.execute("SELECT COUNT(*) FROM folder_permissions WHERE scope=?",
                                   (scope,)).fetchone()[0]
                exists = db.execute("SELECT 1 FROM folder_permissions WHERE scope=? AND path=?",
                                    (scope, path)).fetchone()
                if not exists and count >= PERMISSION_LIMIT:
                    raise ManagementError("permission_limit", "편집 권한 폴더가 너무 많습니다.", 422)
                db.execute("INSERT OR IGNORE INTO folder_permissions VALUES (?,?)", (scope, path))
            else:
                db.execute("DELETE FROM folder_permissions WHERE scope=? AND path=?", (scope, path))

    def relocate(self, scope: str, source: str, destination: str | None) -> None:
        with self.database(write=True) as db:
            assert db is not None
            paths = {row[0] for row in db.execute(
                "SELECT path FROM folder_permissions WHERE scope=?", (scope,))}
            updated = _relocated(paths, source, destination)
            db.execute("DELETE FROM folder_permissions WHERE scope=?", (scope,))
            db.executemany("INSERT INTO folder_permissions VALUES (?,?)",
                           ((scope, path) for path in updated))


class HostedPermissions(DatabasePermissions):
    def __init__(self, store: WebStore) -> None:
        self.store = store

    @contextmanager
    def database(self, *, write: bool) -> Iterator[sqlite3.Connection | None]:
        try:
            with (self.store.transaction() if write else self.store.connect()) as db:
                yield db
        except (OSError, sqlite3.Error, ValueError):
            raise ManagementError("permission_store", "편집 권한 저장 상태를 확인하세요.", 503) from None


class LocalPermissions(DatabasePermissions):
    """Read-only lookups do not create local state; explicit grants create a private DB."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = directory / "folder-permissions.sqlite3"

    @contextmanager
    def database(self, *, write: bool) -> Iterator[sqlite3.Connection | None]:
        db = None
        try:
            if not self.directory.is_absolute() or ".." in self.directory.parts:
                raise ValueError("Invalid state path")
            if any(part.is_symlink() for part in (self.path, *self.path.parents)):
                raise ValueError("Linked state path")
            if any((parent / ".git").exists()
                   for parent in (self.directory, *self.directory.parents)):
                raise ValueError("State must be outside Git")
            if not write and not self.path.exists():
                yield None
                return
            if write:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            private_path(self.directory, directory=True)
            if write and not self.path.exists():
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                os.close(fd)
            private_path(self.path, directory=False)
            db = sqlite3.connect(self.path if write else self.path.as_uri() + "?mode=ro",
                                 uri=not write, timeout=5, isolation_level=None)
            if write:
                db.execute(SCHEMA)
                db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                if write:
                    db.rollback()
                raise
            else:
                if write:
                    db.commit()
        except (OSError, sqlite3.Error, ValueError):
            raise ManagementError("permission_store", "편집 권한 저장 상태를 확인하세요.", 503) from None
        finally:
            if db is not None:
                db.close()
