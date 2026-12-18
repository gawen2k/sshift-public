"""Portable encrypted per-server files and memory-only local credentials."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import secrets
import threading
import time
from collections.abc import Callable
from types import SimpleNamespace

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from sshift.ssh_browser import BrowserService, connect_sftp
from sshift.ssh_diagnostics import ConnectionRequest, DiagnosticError
from sshift.web_auth import WebError
from sshift.web_sites import Site, SiteConnector, host_key, private_key

AAD = b"SSHIFT-SERVER-V1"
ITERATIONS = 600_000
FIELDS = {"name", "host", "port", "username", "root", "host_key", "private_key", "passphrase"}
UNLOCK_SLOT = threading.Lock()


def is_vault_target(target: str) -> bool:
    return re.fullmatch(r"vault-[0-9a-f]{32}", target) is not None


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


def decrypt_file(envelope: object, password: object) -> dict:
    """Fixed KDF parameters bound untrusted file cost; nothing is written to disk."""
    if not isinstance(password, str) or not 8 <= len(password) <= 1024:
        raise ValueError("파일 열기 암호는 8~1024자로 입력하세요.")
    if isinstance(envelope, str):
        if len(envelope.encode()) > 131072:
            raise ValueError("서버 설정 파일이 너무 큽니다.")
        try:
            envelope = json.loads(envelope, object_pairs_hook=unique)
        except (ValueError, RecursionError):
            raise ValueError("서버 설정 파일 형식을 확인하세요.") from None
    if not isinstance(envelope, dict) or set(envelope) != {"format", "version", "kdf", "iterations", "salt", "iv", "ciphertext"}:
        raise ValueError("SSHIFT 서버 설정 파일을 선택하세요.")
    if (envelope["format"] != "sshift-server" or type(envelope["version"]) is not int
            or envelope["version"] != 1 or envelope["kdf"] != "pbkdf2-sha256"
            or type(envelope["iterations"]) is not int or envelope["iterations"] != ITERATIONS):
        raise ValueError("지원하지 않는 서버 설정 파일 형식입니다.")
    values = []
    for field in ("salt", "iv", "ciphertext"):
        raw = envelope[field]
        if not isinstance(raw, str) or len(raw) > 100_000:
            raise ValueError("서버 설정 파일 크기 또는 형식을 확인하세요.")
        values.append(base64.b64decode(raw, validate=True))
    salt, iv, ciphertext = values
    if len(salt) != 16 or len(iv) != 12 or not 16 <= len(ciphertext) <= 65536:
        raise ValueError("서버 설정 파일 크기 또는 형식을 확인하세요.")
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ITERATIONS).derive(password.encode())
    try:
        data = json.loads(AESGCM(key).decrypt(iv, ciphertext, AAD), object_pairs_hook=unique)
    except (InvalidTag, ValueError, UnicodeError, RecursionError):
        raise ValueError("파일 열기 암호가 틀리거나 파일이 손상되었습니다.") from None
    if not isinstance(data, dict) or set(data) not in (FIELDS, FIELDS | {"terminal_enabled"}):
        raise ValueError("서버 설정 내용을 확인하세요.")
    if "terminal_enabled" in data and type(data["terminal_enabled"]) is not bool:
        raise ValueError("서버 설정 내용을 확인하세요.")
    return data


def decode_site(envelope: object, password: object) -> Site:
    data = decrypt_file(envelope, password)
    if (any(not isinstance(data[field], str) for field in FIELDS - {"port"})
            or not 1 <= len(data["name"].strip()) <= 80
            or any(ord(c) < 32 for c in data["name"])
            or type(data["port"]) is not int or not 1 <= data["port"] <= 65535
            or not data["username"] or len(data["username"]) > 64
            or not data["host"] or len(data["host"]) > 253):
        raise ValueError("서버 연결 설정을 확인하세요.")
    connection = ConnectionRequest.parse({"target": f'{data["username"]}@{data["host"]}', "root": data["root"]})
    username, host = connection.target.split("@", 1)
    known_key = host_key(data["host_key"])
    key = private_key(data["private_key"], data["passphrase"])
    terminal_enabled = bool(data.get("terminal_enabled", False))
    return Site("vault-" + secrets.token_hex(16), "local", data["name"].strip(), host,
                data["port"], username, connection.root, known_key, key.encode(), 1,
                terminal_enabled=terminal_enabled)


class LocalVault:
    def __init__(
        self,
        browser: BrowserService,
        clock: Callable[[], float] = time.monotonic,
        on_lock: Callable[[str], None] | None = None,
    ):
        self.browser = browser
        self.clock = clock
        self.on_lock = on_lock
        self.sites: dict[str, Site] = {}
        self.expires: dict[str, float] = {}
        self.pending: dict[asyncio.Task, str] = {}
        self.settings = SimpleNamespace(allowed_private_ips=())
        self.connector = SiteConnector(self, local_network=True)

    def permission_scope(self, connection: ConnectionRequest) -> str:
        if is_vault_target(connection.target):
            site = self.get(connection.target)
            values = ["vault", site.host, site.port, site.username, site.root, site.host_key]
        else:
            values = ["ssh", connection.target, connection.root]
        return hashlib.sha256(json.dumps(values).encode()).hexdigest()

    def decrypt(self, site: Site) -> bytes:
        return self.get(site.id).credential

    def get(self, site_id: str) -> Site:
        if site_id not in self.sites:
            raise WebError("vault_locked", "서버 설정 파일을 암호로 다시 여세요.", 410)
        self.expires[site_id] = self.clock() + 600
        return self.sites[site_id]

    async def unlock(self, envelope: object, password: object) -> Site:
        if len(self.sites) >= 32:
            raise WebError("vault_limit", "열린 서버 파일을 잠근 뒤 다시 시도하세요.", 409)
        if not UNLOCK_SLOT.acquire(blocking=False):
            raise WebError("busy", "다른 서버 파일을 여는 중입니다.", 409)
        def decode():
            try:
                return decode_site(envelope, password)
            finally:
                UNLOCK_SLOT.release()
        site = await asyncio.to_thread(decode)
        if len(self.sites) >= 32:
            raise WebError("vault_limit", "열린 서버 파일을 잠근 뒤 다시 시도하세요.", 409)
        self.sites[site.id] = site
        self.expires[site.id] = self.clock() + 600
        return site

    async def connect(self, connection: ConnectionRequest):
        if not is_vault_target(connection.target):
            return await connect_sftp(connection)
        site = self.get(connection.target)
        if connection.root != site.root:
            raise DiagnosticError("invalid_root")
        return await self.connector.connect(site, connection)

    async def open(self, connection: ConnectionRequest):
        site = self.get(connection.target)
        if connection.root != site.root:
            raise DiagnosticError("invalid_root")
        task = asyncio.current_task()
        assert task is not None
        self.pending[task] = site.id
        try:
            listing = await self.browser.open(connection)
            self.get(site.id)
            return listing
        finally:
            self.pending.pop(task, None)

    def lock(self, site_id: str) -> None:
        self.sites.pop(site_id, None)
        self.expires.pop(site_id, None)
        for task, target in list(self.pending.items()):
            if target == site_id:
                task.cancel()
        for key, ctx in list(self.browser._contexts.items()):
            if ctx.connection.target == site_id:
                self.browser.discard(key)
        if self.on_lock is not None:
            self.on_lock(site_id)

    def prune(self):
        for site_id, expiry in list(self.expires.items()):
            active = [ctx.expires for ctx in self.browser._contexts.values()
                      if ctx.connection.target == site_id]
            if max([expiry, *active]) <= self.clock():
                self.lock(site_id)

    async def sweep(self):
        while True:
            await asyncio.sleep(5)
            self.prune()

    def close(self):
        for site_id in list(self.sites):
            self.lock(site_id)
