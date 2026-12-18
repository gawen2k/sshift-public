"""Account-owned connection sites; encrypted keys and isolated, pinned OpenSSH."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Protocol

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from sshift import text_editor
from sshift.folder_permissions import HostedPermissions
from sshift.host_metrics import blocked_metrics_runner
from sshift.sftp import SftpSession
from sshift.ssh_browser import (
    BrowseRequest,
    BrowserError,
    BrowserService,
    DownloadLease,
    Listing,
    OperationRequest,
    PermissionRequest,
    sftp_command,
)
from sshift.ssh_diagnostics import CommandResult, ConnectionRequest, DiagnosticService, run_ssh
from sshift.ssh_storage import StorageSnapshot
from sshift.ssh_terminal import PtyHandle, PtyProcess, terminal_ssh_command
from sshift.web_auth import User, WebError, require_session
from sshift.web_settings import WebSettings
from sshift.web_store import WebStore

KEY_SLOT = threading.Lock()


def private_key(raw: object, passphrase: object = "") -> str:
    if (
        not isinstance(raw, str)
        or not isinstance(passphrase, str)
        or len(raw.encode()) > 32768
        or len(passphrase) > 1024
    ):
        raise ValueError("SSH 개인 키를 확인하세요.")
    if not KEY_SLOT.acquire(blocking=False):
        raise WebError("busy", "다른 개인 키를 확인 중입니다. 잠시 후 다시 시도하세요.", 409)
    try:
        # A malicious encrypted key may request arbitrarily expensive KDF parameters.
        # Limit its CPU lifetime; keys/passphrases travel only through memory pipes.
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-m", "sshift.key_material"],
            input=json.dumps({"key": raw, "passphrase": passphrase}).encode(),
            capture_output=True,
            timeout=5,
            check=False,
            env={"PATH": os.defpath, "LC_ALL": "C.UTF-8"},
        )
        if result.returncode or len(result.stdout) > 65536:
            raise ValueError("Invalid key")
        data = json.loads(result.stdout)
        if data.get("error") == "unsupported":
            raise ValueError("지원되지 않는 개인 키 암호화 형식입니다.")
        if not isinstance(data.get("key"), str):
            raise ValueError("Invalid key")
        return str(data["key"])
    except subprocess.TimeoutExpired:
        raise WebError(
            "key_timeout", "개인 키 검증 시간이 초과되었습니다. 키의 암호화 설정을 확인하세요.", 422
        ) from None
    except (OSError, ValueError, TypeError):
        raise ValueError(
            "개인 키 형식과 암호를 확인하세요. RSA 2048비트 이상·ECDSA·Ed25519를 지원합니다."
        ) from None
    finally:
        KEY_SLOT.release()


def host_key(raw: object) -> str:
    if not isinstance(raw, str) or len(raw) > 4096:
        raise ValueError("SSH 호스트 공개 키를 확인하세요.")
    parts = raw.strip().split()
    if len(parts) != 2 or parts[0] not in {
        "ssh-ed25519",
        "ssh-rsa",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
    }:
        raise ValueError("호스트 공개 키의 종류와 base64 값만 입력하세요.")
    try:
        key = serialization.load_ssh_public_key(raw.strip().encode())
        if isinstance(key, rsa.RSAPublicKey) and key.key_size < 2048:
            raise ValueError("Weak key")
    except (ValueError, TypeError):
        raise ValueError("SSH 호스트 공개 키 형식이 유효하지 않습니다.") from None
    return " ".join(parts)


def fingerprint(key: str) -> str:
    return "SHA256:" + base64.b64encode(
        hashlib.sha256(base64.b64decode(key.split()[1])).digest()
    ).decode().rstrip("=")


@dataclass(frozen=True)
class Site:
    id: str
    owner: str
    name: str
    host: str
    port: int
    username: str
    root: str
    host_key: str
    credential: bytes
    revision: int
    terminal_enabled: bool = False

    def public(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "root": self.root,
            "fingerprint": fingerprint(self.host_key),
            "host_key": self.host_key,
            "revision": self.revision,
            "auth_method": "private_key",
            "terminal_enabled": self.terminal_enabled,
        }


class SiteService:
    def __init__(
        self, store: WebStore, settings: WebSettings, clock: Callable[[], float] = time.time
    ) -> None:
        self.store, self.settings = store, settings
        self.clock = clock
        self.cipher = Fernet(settings.credential_key.encode())

    def get(self, user: User, site_id: str) -> Site:
        with self.store.connect() as db:
            row = db.execute(
                "SELECT * FROM sites WHERE id=? AND owner_id=? AND enabled=1", (site_id, user.id)
            ).fetchone()
        if row is None:
            raise WebError("not_found", "연결 사이트를 찾을 수 없습니다.", 404)
        return Site(
            row["id"],
            row["owner_id"],
            row["name"],
            row["host"],
            row["port"],
            row["username"],
            row["root"],
            row["host_key"],
            row["credential"],
            row["revision"],
            bool(row["terminal_enabled"]),
        )

    def list(self, user: User) -> list[dict[str, object]]:
        with self.store.connect() as db:
            ids = [
                row[0]
                for row in db.execute(
                    "SELECT id FROM sites WHERE owner_id=? AND enabled=1 ORDER BY created LIMIT 100",
                    (user.id,),
                )
            ]
        return [self.get(user, site_id).public() for site_id in ids]

    def save(self, user: User, data: object, site_id: str | None = None) -> Site:
        required = {
            "name",
            "host",
            "port",
            "username",
            "root",
            "host_key",
            "private_key",
            "passphrase",
        }
        if not isinstance(data, dict) or set(data) not in (required, required | {"terminal_enabled"}):
            raise ValueError("연결 사이트 입력을 확인하세요.")
        terminal_enabled_raw = data.get("terminal_enabled")
        if terminal_enabled_raw is not None and type(terminal_enabled_raw) is not bool:
            raise ValueError("터미널 허용 설정을 확인하세요.")
        name, host, port, username = data["name"], data["host"], data["port"], data["username"]
        if not isinstance(data["private_key"], str) or not isinstance(data["passphrase"], str):
            raise ValueError("개인 키와 암호 입력을 확인하세요.")
        if (
            not isinstance(name, str)
            or not 1 <= len(name.strip()) <= 80
            or any(ord(c) < 32 for c in name)
            or not isinstance(host, str)
            or type(port) is not int
            or not 1 <= port <= 65535
            or not isinstance(username, str)
        ):
            raise ValueError("사이트 이름·호스트·포트·사용자를 확인하세요.")
        connection = ConnectionRequest.parse({"target": f"{username}@{host}", "root": data["root"]})
        host = connection.target.split("@", 1)[1].lower().rstrip(".")
        username = connection.target.split("@", 1)[0]
        if not host or len(host) > 253:
            raise ValueError("SSH 호스트를 확인하세요.")
        known_key = host_key(data["host_key"])
        now = int(time.time())
        old = self.get(user, site_id) if site_id else None
        if old and not data["private_key"]:
            # Preserve an existing key; ciphertext binding includes account and site ID.
            if data["passphrase"]:
                raise ValueError("개인 키 변경 시 키와 암호를 함께 입력하세요.")
            encrypted = old.credential
        else:
            key = private_key(data["private_key"], data["passphrase"])
            site_id = site_id or uuid.uuid4().hex
            encrypted = self.cipher.encrypt(
                json.dumps({"owner": user.id, "site": site_id, "key": key}).encode()
            )
        terminal_enabled = (
            bool(terminal_enabled_raw)
            if terminal_enabled_raw is not None
            else (old.terminal_enabled if old else False)
        )
        assert site_id is not None
        with self.store.transaction() as db:
            require_session(db, user, int(self.clock()))
            if old:
                changed = db.execute(
                    "UPDATE sites SET name=?,host=?,port=?,username=?,root=?,host_key=?,credential=?,terminal_enabled=?,revision=revision+1,updated=? WHERE id=? AND owner_id=? AND enabled=1 AND revision=?",
                    (
                        name.strip(),
                        host,
                        port,
                        username,
                        connection.root,
                        known_key,
                        encrypted,
                        1 if terminal_enabled else 0,
                        now,
                        site_id,
                        user.id,
                        old.revision,
                    ),
                ).rowcount
                if not changed:
                    raise WebError(
                        "site_changed", "연결 사이트가 변경되었습니다. 목록을 새로고침하세요.", 409
                    )
            else:
                if (
                    db.execute(
                        "SELECT count(*) FROM sites WHERE owner_id=?", (user.id,)
                    ).fetchone()[0]
                    >= 100
                ):
                    raise WebError(
                        "site_limit", "계정당 연결 사이트는 100개까지 등록할 수 있습니다.", 409
                    )
                db.execute(
                    "INSERT INTO sites (id,owner_id,name,host,port,username,root,host_key,credential,terminal_enabled,created,updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        site_id,
                        user.id,
                        name.strip(),
                        host,
                        port,
                        username,
                        connection.root,
                        known_key,
                        encrypted,
                        1 if terminal_enabled else 0,
                        now,
                        now,
                    ),
                )
        return self.get(user, site_id)

    def retire(self, user: User, site_id: str) -> None:
        self.get(user, site_id)
        with self.store.transaction() as db:
            require_session(db, user, int(self.clock()))
            # Archive metadata instead of deleting operational records or credentials.
            db.execute(
                "UPDATE sites SET enabled=0,revision=revision+1 WHERE id=? AND owner_id=?",
                (site_id, user.id),
            )

    def decrypt(self, site: Site) -> bytes:
        try:
            data = json.loads(self.cipher.decrypt(site.credential))
            if (
                data["owner"] != site.owner
                or data["site"] != site.id
                or not isinstance(data["key"], str)
            ):
                raise ValueError("Invalid binding")
            return data["key"].encode()
        except (InvalidToken, ValueError, KeyError, TypeError):
            raise WebError(
                "credential_unavailable", "SSH 개인 키를 확인할 수 없습니다. 다시 등록하세요.", 422
            ) from None


async def resolve(host: str, port: int) -> list[str]:
    try:
        results = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
        return list(dict.fromkeys(str(item[4][0]) for item in results))
    except OSError:
        raise WebError("unreachable", "SSH 대상의 주소를 확인할 수 없습니다.", 502) from None


async def bounded_ssh(command: list[str]) -> CommandResult:
    return await run_ssh(command, stdout_limit=2 * 1024 * 1024)


class NetworkSettings(Protocol):
    @property
    def allowed_private_ips(self) -> tuple[str, ...]: ...


class ConnectorCredentials(Protocol):
    @property
    def settings(self) -> NetworkSettings: ...

    def decrypt(self, site: Site) -> bytes: ...


class SiteConnector:
    def __init__(
        self,
        sites: ConnectorCredentials,
        resolver: Callable[[str, int], Awaitable[list[str]]] = resolve,
        runner: Callable[[list[str]], Awaitable[CommandResult]] = bounded_ssh,
        session_factory: Callable[..., Awaitable[SftpSession]] = SftpSession.connect,
        terminal_factory: Callable[..., Awaitable[PtyHandle]] | None = None,
        *, local_network: bool = False,
    ) -> None:
        self.sites, self.resolver, self.runner = sites, resolver, runner
        self.session_factory = session_factory
        self.terminal_factory = terminal_factory
        self.local_network = local_network

    @asynccontextmanager
    async def isolated(self, site: Site, command: list[str]) -> AsyncIterator[list[str]]:
        allowed_private_ips = self.sites.settings.allowed_private_ips
        try:
            async with asyncio.timeout(5):
                addresses = await self.resolver(site.host, site.port)
        except TimeoutError:
            raise WebError("timeout", "SSH 주소 확인 시간이 초과되었습니다.", 504) from None
        if not addresses or len(addresses) > 16:
            raise WebError("unreachable", "SSH 대상 주소를 확인할 수 없습니다.", 502)
        for address in addresses:
            try:
                ip = ipaddress.ip_address(address)
                if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                    ip = ip.ipv4_mapped
            except ValueError:
                raise WebError(
                    "host_not_allowed", "SSH 대상 주소가 유효하지 않습니다.", 403
                ) from None
            # Never allow loopback, unspecified, multicast, link-local or OCI metadata.
            if (
                ip.is_loopback
                or ip.is_unspecified
                or ip.is_multicast
                or ip.is_link_local
                or (not self.local_network and not ip.is_global and address not in allowed_private_ips)
            ):
                raise WebError("host_not_allowed", "이 SSH 대상 주소는 연결할 수 없습니다.", 403)
        address = addresses[0]  # Pin the exact validated address; SSH never resolves it again.
        fds: list[int] = []
        try:
            for label, data in (
                ("sshift-key", self.sites.decrypt(site)),
                ("sshift-known-hosts", f"sshift-{site.id} {site.host_key}\n".encode()),
            ):
                import fcntl

                fd = os.memfd_create(label, os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
                fds.append(fd)
                os.fchmod(fd, 0o600)
                if os.write(fd, data) != len(data):
                    raise OSError("Incomplete credential")
                fcntl.fcntl(fd, fcntl.F_ADD_SEALS,
                            fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
            paths = [f"/proc/{os.getpid()}/fd/{fd}" for fd in fds]
            options = ["-F", "/dev/null", "-i", paths[0], "-p", str(site.port)]
            for option in (
                "IdentitiesOnly=yes",
                "IdentityAgent=none",
                "ProxyCommand=none",
                "ProxyJump=none",
                "CanonicalizeHostname=no",
                "PreferredAuthentications=publickey",
                "PasswordAuthentication=no",
                "KbdInteractiveAuthentication=no",
                "GSSAPIAuthentication=no",
                "HostbasedAuthentication=no",
                "PKCS11Provider=none",
                f"UserKnownHostsFile={paths[1]}",
                "GlobalKnownHostsFile=/dev/null",
                f"HostKeyAlias=sshift-{site.id}",
            ):
                options.extend(("-o", option))
            isolated = [
                command[0],
                *options,
                *command[1:-2],
                f"{site.username}@{address}",
                command[-1],
            ]
            yield isolated
        except TimeoutError:
            raise WebError("timeout", "SSH 주소 확인 시간이 초과되었습니다.", 504) from None
        finally:
            for fd in fds:
                os.close(fd)

    async def run(self, site: Site, command: list[str]) -> CommandResult:
        async with self.isolated(site, command) as isolated:
            return await self.runner(isolated)

    async def connect(self, site: Site, connection: ConnectionRequest) -> SftpSession:
        # The VERSION response confirms authentication completed. Destroy both
        # memfds immediately afterwards; the established channel needs no key.
        async with self.isolated(site, sftp_command(connection)) as isolated:
            return await self.session_factory(isolated)

    async def connect_terminal(
        self, site: Site, initial_dir: str, cols: int, rows: int
    ) -> PtyHandle:
        command = terminal_ssh_command(site.id, initial_dir)
        if self.terminal_factory is not None:
            async with self.isolated(site, command) as isolated:
                return await self.terminal_factory(isolated, cols, rows)
        cm = self.isolated(site, command)
        isolated = await cm.__aenter__()
        closed = False
        loop = asyncio.get_running_loop()
        timer: asyncio.TimerHandle | None = None

        def release_credentials() -> None:
            nonlocal closed, timer
            if closed:
                return
            closed = True
            if timer is not None:
                timer.cancel()
                timer = None
            loop.create_task(cm.__aexit__(None, None, None))

        timer = loop.call_later(10.0, release_credentials)
        try:
            return await PtyProcess.spawn(
                isolated,
                cols,
                rows,
                on_first_output=release_credentials,
                on_cleanup=release_credentials,
            )
        except BaseException:
            release_credentials()
            raise


@dataclass
class Binding:
    owner: str
    session: str
    site: str
    revision: int
    service: BrowserService
    expires: float


@dataclass
class PendingBinding:
    owner: str
    session: str
    site: str
    service: BrowserService
    task: asyncio.Task


class HostedBrowser:
    def __init__(
        self,
        sites: SiteService,
        connector: SiteConnector,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.sites, self.connector, self.clock = sites, connector, clock
        self.slot = threading.Lock()
        self.bindings: dict[str, Binding] = {}
        self.pending: dict[asyncio.Task, PendingBinding] = {}

    def prune(self) -> None:
        for key, value in list(self.bindings.items()):
            if value.expires <= self.clock() or key not in value.service._contexts:
                self.discard(key)

    def discard(self, key: str) -> None:
        binding = self.bindings.pop(key, None)
        if binding is not None:
            binding.service.close_all()

    def invalidate(self, *, owner: str | None = None, session: str | None = None,
                   site: str | None = None) -> None:
        for key, binding in list(self.bindings.items()):
            if ((owner is None or binding.owner == owner)
                    and (session is None or binding.session == session)
                    and (site is None or binding.site == site)):
                self.discard(key)
        for value in list(self.pending.values()):
            if ((owner is None or value.owner == owner)
                    and (session is None or value.session == session)
                    and (site is None or value.site == site)):
                value.task.get_loop().call_soon_threadsafe(value.task.cancel)

    async def sweep(self) -> None:
        while True:
            await asyncio.sleep(5)
            self.prune()
            # Also close channels for sessions revoked outside this process.
            for key, binding in list(self.bindings.items()):
                try:
                    with self.sites.store.connect() as db:
                        row = db.execute(
                            "SELECT u.id,u.email,u.display_name,u.role,s.csrf FROM users u JOIN sessions s ON s.user_id=u.id WHERE u.id=? AND s.digest=?",
                            (binding.owner, binding.session),
                        ).fetchone()
                        if row is None:
                            self.discard(key)
                            continue
                        user = User(row[0], row[1], row[2], row[3], row[4], binding.session)
                        require_session(db, user, int(self.sites.clock()))
                    self.binding(user, key)
                except (WebError, BrowserError, sqlite3.Error):
                    self.discard(key)

    async def aclose(self) -> None:
        pending = list(self.pending)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        services = [binding.service for binding in self.bindings.values()]
        self.bindings.clear()
        await asyncio.gather(*(service.aclose() for service in services), return_exceptions=True)

    def runner(self, site: Site) -> Callable[[list[str]], Awaitable[CommandResult]]:
        async def run(command: list[str]) -> CommandResult:
            return await self.connector.run(site, command)

        return run

    async def diagnose(self, user: User, site_id: str) -> str:
        site = self.sites.get(user, site_id)
        return await DiagnosticService(self.runner(site), slot=self.slot).diagnose(
            ConnectionRequest(site.id, site.root)
        )

    async def open(self, user: User, site_id: str) -> Listing:
        with self.sites.store.connect() as db:
            require_session(db, user, int(self.sites.clock()))
        self.prune()
        if len(self.bindings) >= 32:
            raise BrowserError("context_limit")
        site = self.sites.get(user, site_id)
        async def connect(connection: ConnectionRequest) -> SftpSession:
            return await self.connector.connect(site, connection)

        scope = hashlib.sha256(json.dumps([
            user.id, site.id, site.host, site.port, site.username, site.root, site.host_key,
        ]).encode()).hexdigest()
        service = BrowserService(connect, slot=self.slot, clock=self.clock,
                                 permissions=HostedPermissions(self.sites.store),
                                 permission_scope=lambda connection: scope,
                                 metrics_runner=blocked_metrics_runner)
        task = asyncio.current_task()
        assert task is not None
        self.pending[task] = PendingBinding(user.id, user.session, site.id, service, task)
        try:
            listing = await service.open(ConnectionRequest(site.id, site.root))
            with self.sites.store.connect() as db:
                require_session(db, user, int(self.sites.clock()))
            if self.sites.get(user, site_id).revision != site.revision:
                raise WebError("site_changed", "연결 사이트가 변경되었습니다. 다시 여세요.", 409)
        except BaseException:
            await service.aclose()
            raise
        finally:
            self.pending.pop(task, None)
        self.bindings[listing["context"]] = Binding(
            user.id, user.session, site.id, site.revision, service, self.clock() + 600
        )
        return listing

    def binding(self, user: User, key: str) -> Binding:
        self.prune()
        binding = self.bindings.get(key)
        if binding is None or binding.owner != user.id or binding.session != user.session:
            raise BrowserError("context_expired")
        try:
            with self.sites.store.connect() as db:
                require_session(db, user, int(self.sites.clock()))
        except WebError:
            self.invalidate(owner=user.id, session=user.session)
            raise
        try:
            site = self.sites.get(user, binding.site)
        except WebError:
            self.discard(key)
            raise BrowserError("context_expired") from None
        if site.revision != binding.revision:
            self.discard(key)
            raise BrowserError("context_expired")
        return binding

    async def list(self, user: User, request: BrowseRequest) -> Listing:
        binding = self.binding(user, request.context)
        try:
            result = await binding.service.list(request)
        except BaseException:
            if request.context not in binding.service._contexts:
                self.discard(request.context)
            raise
        self.binding(user, request.context)
        binding.expires = self.clock() + 600
        return result

    async def storage(self, user: User, key: str) -> StorageSnapshot:
        binding = self.binding(user, key)
        try:
            result = await binding.service.storage(key)
        except BaseException:
            if key not in binding.service._contexts:
                self.discard(key)
            raise
        self.binding(user, key)
        binding.expires = self.clock() + 600
        return result

    async def metrics(self, user: User, key: str) -> dict[str, object]:
        binding = self.binding(user, key)
        site = self.sites.get(user, binding.site)
        if site.revision != binding.revision:
            self.discard(key)
            raise BrowserError("context_expired")

        async def run(command: list[str]) -> CommandResult:
            return await self.connector.run(site, command)

        try:
            result = await binding.service.metrics(key, runner=run)
        except BaseException:
            if key not in binding.service._contexts:
                self.discard(key)
            raise
        self.binding(user, key)
        binding.expires = self.clock() + 600
        return result

    def _transfer_check(self, user: User, key: str) -> None:
        binding = self.binding(user, key)
        binding.expires = self.clock() + 600

    def activity(self, user: User, key: str) -> None:
        binding = self.binding(user, key)
        try:
            binding.service.activity(key)
        except BrowserError:
            self.discard(key)
            raise
        binding.expires = binding.service._contexts[key].expires

    async def download(self, user: User, request: OperationRequest) -> DownloadLease:
        binding = self.binding(user, request.context)
        lease = await binding.service.download(
            request, lambda: self._transfer_check(user, request.context),
        )

        def cleanup_binding() -> None:
            if request.context not in binding.service._contexts:
                self.discard(request.context)

        lease.on_close = cleanup_binding
        return lease

    async def download_folder(self, user: User, request: OperationRequest) -> DownloadLease:
        binding = self.binding(user, request.context)
        try:
            lease = await binding.service.download_folder(
                request, lambda: self._transfer_check(user, request.context),
            )
        except BaseException:
            if request.context not in binding.service._contexts:
                self.discard(request.context)
            raise

        def cleanup_binding() -> None:
            if request.context not in binding.service._contexts:
                self.discard(request.context)

        lease.on_close = cleanup_binding
        return lease

    async def read_text(self, user: User, request: BrowseRequest) -> dict[str, object]:
        binding = self.binding(user, request.context)
        try:
            return await binding.service.read_text(
                request, lambda: self._transfer_check(user, request.context),
            )
        except BaseException:
            if request.context not in binding.service._contexts:
                self.discard(request.context)
            raise

    async def save_text(self, user: User, request: text_editor.SaveRequest,
                        chunks: AsyncIterable[bytes]) -> dict[str, object]:
        binding = self.binding(user, request.context)
        try:
            return await binding.service.save_text(
                request, chunks, lambda: self._transfer_check(user, request.context),
            )
        except BaseException:
            if request.context not in binding.service._contexts:
                self.discard(request.context)
            raise

    async def set_permissions(self, user: User, request: PermissionRequest) -> dict[str, object]:
        binding = self.binding(user, request.context)
        try:
            return await binding.service.set_permissions(
                request, lambda: self._transfer_check(user, request.context))
        except BaseException:
            if request.context not in binding.service._contexts:
                self.discard(request.context)
            raise

    async def operate(self, user: User, request: OperationRequest,
                      chunks: AsyncIterable[bytes] | None = None) -> dict[str, object]:
        binding = self.binding(user, request.context)
        try:
            return await binding.service.operate(
                request, chunks, lambda: self._transfer_check(user, request.context),
            )
        except BaseException:
            if request.context not in binding.service._contexts:
                self.discard(request.context)
            raise

    def close(self, user: User, key: str) -> None:
        binding = self.binding(user, key)
        binding.service.close(key)
        self.bindings.pop(key, None)
