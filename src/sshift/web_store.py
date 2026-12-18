"""SSHIFT-owned SQLite state; transactional OTP/session/site ownership boundaries."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
 id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL DEFAULT '',
 role TEXT NOT NULL CHECK(role IN ('admin','member')),
 status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','disabled')),
 epoch INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL, last_login INTEGER
);
CREATE TABLE IF NOT EXISTS challenges (
 id TEXT PRIMARY KEY, email TEXT NOT NULL, purpose TEXT NOT NULL,
 digest TEXT NOT NULL, expires INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 UNIQUE(email,purpose)
);
CREATE TABLE IF NOT EXISTS sessions (
 digest TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), epoch INTEGER NOT NULL,
 csrf TEXT NOT NULL, created INTEGER NOT NULL, seen INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rate_events (key TEXT NOT NULL, at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS rate_event_key ON rate_events(key,at);
CREATE TABLE IF NOT EXISTS sites (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id), name TEXT NOT NULL,
 host TEXT NOT NULL, port INTEGER NOT NULL, username TEXT NOT NULL, root TEXT NOT NULL,
 host_key TEXT NOT NULL, credential BLOB NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
 enabled INTEGER NOT NULL DEFAULT 1, terminal_enabled INTEGER NOT NULL DEFAULT 0,
 created INTEGER NOT NULL, updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS folder_permissions (
 scope TEXT NOT NULL, path TEXT NOT NULL, PRIMARY KEY (scope,path)
);
"""


def private_path(path: Path, *, directory: bool) -> None:
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError("SSHIFT 상태 경로에 심볼릭 링크를 사용할 수 없습니다.")
    info = path.stat()
    if (
        info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
        or (not stat.S_ISDIR(info.st_mode) if directory else not stat.S_ISREG(info.st_mode))
    ):
        raise ValueError("SSHIFT 상태는 실행 계정 소유의 전용 비공개 경로여야 합니다.")


class WebStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        if any(part.is_symlink() for part in (directory, *directory.parents)):
            raise ValueError("SSHIFT 상태 경로에 링크가 있습니다.")
        directory.mkdir(mode=0o700, exist_ok=True)
        private_path(directory, directory=True)
        self.path = directory / "sshift-web.sqlite3"
        if not self.path.exists():
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        private_path(self.path, directory=False)
        with self.connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2):
                raise ValueError("지원하지 않는 SSHIFT 상태 버전입니다.")
            db.executescript(SCHEMA)
            if version == 1:
                cols = {row[1] for row in db.execute("PRAGMA table_info(sites)")}
                if "terminal_enabled" not in cols:
                    db.execute(
                        "ALTER TABLE sites ADD COLUMN terminal_enabled INTEGER NOT NULL DEFAULT 0"
                    )
            db.execute("PRAGMA user_version=2")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        private_path(self.directory, directory=True)
        private_path(self.path, directory=False)
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.rollback()
                raise
            else:
                db.commit()
