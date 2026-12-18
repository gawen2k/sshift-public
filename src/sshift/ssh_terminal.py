"""Bounded, memory-only WebSocket PTY terminal sessions over OpenSSH."""

from __future__ import annotations

import asyncio
import codecs
import fcntl
import hashlib
import json
import os
import pty
import re
import secrets
import shlex
import signal
import struct
import termios
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

from fastapi import WebSocket, WebSocketDisconnect

from sshift.ssh_browser import parse_context, unsafe_text

GLOBAL_SESSION_LIMIT = 16
OWNER_SESSION_LIMIT = 4
TICKET_TTL = 30.0
AUTH_TIMEOUT = 5.0
IDLE_TIMEOUT = 600.0
HEARTBEAT_INTERVAL = 25.0
INPUT_FRAME_LIMIT = 16384
MAX_PTY_WRITE_BUFFER = 512 * 1024
COLS_MIN, COLS_MAX = 20, 400
ROWS_MIN, ROWS_MAX = 5, 200

TERMINAL_ERRORS: dict[str, tuple[int, str]] = {
    "invalid_request": (400, "터미널 요청 내용을 다시 확인하세요."),
    "terminal_disabled": (403, "이 서버에서는 웹 터미널이 허용되어 있지 않습니다."),
    "session_not_found": (404, "터미널 세션을 찾을 수 없습니다."),
    "terminal_limit": (409, "열린 터미널이 너무 많습니다. 기존 터미널을 닫고 다시 시도하세요."),
    "context_expired": (410, "탐색 정보가 만료되었습니다. 파일 탐색을 다시 열어 연결하세요."),
    "ssh_unavailable": (503, "OpenSSH 실행기를 사용할 수 없습니다. 설치 상태를 확인하세요."),
}

WS_ERROR_MESSAGES: dict[str, str] = {
    "auth_failed": "터미널 인증에 실패했습니다. 터미널을 다시 여세요.",
    "terminal_disabled": "터미널 허용이 해제되었거나 세션이 만료되었습니다.",
    "idle_timeout": "10분 동안 입력이 없어 터미널을 종료했습니다.",
    "session_closed": "터미널 연결이 종료되었습니다.",
    "ssh_unavailable": "터미널 SSH 프로세스를 시작할 수 없습니다.",
}


class TerminalError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        self.status, self.message = TERMINAL_ERRORS[code]
        super().__init__(self.message)


def parse_session_id(raw: object) -> str:
    if not isinstance(raw, str) or not re.fullmatch(r"term-[0-9a-f]{32}", raw):
        raise ValueError("Invalid terminal session id")
    return raw


def parse_size(cols: object, rows: object) -> tuple[int, int]:
    if type(cols) is not int or type(rows) is not int:
        raise ValueError("Invalid terminal size")
    if not (COLS_MIN <= cols <= COLS_MAX and ROWS_MIN <= rows <= ROWS_MAX):
        raise ValueError("Terminal size out of bounds")
    return cols, rows


def parse_relative_path(raw: object) -> str:
    if raw is None or raw == "":
        return ""
    if (
        not isinstance(raw, str)
        or len(raw.encode("utf-8", "surrogatepass")) > 1024
        or unsafe_text(raw)
        or any(part in {"", ".", ".."} for part in raw.split("/"))
    ):
        raise ValueError("Invalid terminal path")
    return raw


def resolve_initial_dir(root: str, relative_path: str) -> str:
    base = root.rstrip("/") or "/"
    if not relative_path:
        return base
    return f"/{relative_path}" if base == "/" else f"{base}/{relative_path}"


@dataclass(frozen=True)
class TerminalOpenRequest:
    context: str
    path: str
    cols: int
    rows: int
    allow_terminal: bool | None = None

    @classmethod
    def parse(cls, data: object, *, allow_flag: bool) -> TerminalOpenRequest:
        if not isinstance(data, dict):
            raise ValueError("Invalid terminal open request")
        allowed = {"context", "cols", "rows", "path"}
        if allow_flag:
            allowed.add("allow_terminal")
        if not {"context", "cols", "rows"}.issubset(data) or not set(data).issubset(allowed):
            raise ValueError("Invalid terminal open fields")
        context = parse_context(data["context"])
        path = parse_relative_path(data.get("path", ""))
        cols, rows = parse_size(data["cols"], data["rows"])
        allow_terminal: bool | None = None
        if "allow_terminal" in data:
            if type(data["allow_terminal"]) is not bool:
                raise ValueError("Invalid allow_terminal")
            allow_terminal = data["allow_terminal"]
        return cls(context=context, path=path, cols=cols, rows=rows, allow_terminal=allow_terminal)


def terminal_ssh_command(target: str, initial_dir: str | None = None) -> list[str]:
    """Build an interactive PTY OpenSSH command compatible with SiteConnector.isolated."""
    options = (
        "BatchMode=yes",
        "StrictHostKeyChecking=yes",
        "VerifyHostKeyDNS=no",
        "UpdateHostKeys=no",
        "CheckHostIP=no",
        "ConnectTimeout=8",
        "ConnectionAttempts=1",
        "ClearAllForwardings=yes",
        "ForwardAgent=no",
        "ForwardX11=no",
        "Tunnel=no",
        "PermitLocalCommand=no",
        "AddKeysToAgent=no",
        "ControlMaster=no",
        "ControlPath=none",
        "ControlPersist=no",
        "ForkAfterAuthentication=no",
        "LogLevel=ERROR",
        "ServerAliveInterval=30",
        "ServerAliveCountMax=3",
    )
    command = ["ssh", "-tt"]
    for option in options:
        command.extend(("-o", option))
    if initial_dir:
        remote_cmd = f"cd -- {shlex.quote(initial_dir)} 2>/dev/null; exec ${{SHELL:-/bin/sh}} -l"
    else:
        remote_cmd = "exec ${SHELL:-/bin/sh} -l"
    command.extend(("--", target, remote_cmd))
    return command


class PtyHandle(Protocol):
    async def read(self) -> bytes: ...
    def write(self, data: bytes) -> None: ...
    def resize(self, cols: int, rows: int) -> None: ...
    def returncode(self) -> int | None: ...
    async def aclose(self) -> None: ...


PtyStarter = Callable[[int, int], Awaitable[PtyHandle]]


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    packed = struct.pack("HHHH", rows, cols, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)


class PtyProcess:
    """Async Linux PTY wrapper for an interactive subprocess."""

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        master_fd: int,
        on_cleanup: Callable[[], None] | None = None,
    ) -> None:
        self._process = process
        self._master_fd: int | None = master_fd
        self._on_cleanup = on_cleanup
        self._loop = asyncio.get_running_loop()
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=256)
        self._write_buffer = bytearray()
        self._writer_registered = False
        self._closed = False
        self._first_output_seen = False
        os.set_blocking(master_fd, False)
        self._loop.add_reader(master_fd, self._on_readable)

    @classmethod
    async def spawn(
        cls,
        command: list[str],
        cols: int,
        rows: int,
        *,
        env: dict[str, str] | None = None,
        on_first_output: Callable[[], None] | None = None,
        on_cleanup: Callable[[], None] | None = None,
    ) -> PtyProcess:
        master_fd, slave_fd = pty.openpty()
        try:
            _set_winsize(master_fd, cols, rows)
            child_env = dict(os.environ) if env is None else dict(env)
            child_env.setdefault("TERM", "xterm-256color")
            child_env["SSH_ASKPASS_REQUIRE"] = "never"
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
                env=child_env,
            )
        except OSError:
            os.close(master_fd)
            os.close(slave_fd)
            if on_cleanup is not None:
                on_cleanup()
            raise TerminalError("ssh_unavailable") from None
        os.close(slave_fd)
        instance = cls(process, master_fd, on_cleanup=on_cleanup)
        instance._on_first_output = on_first_output
        return instance

    _on_first_output: Callable[[], None] | None = None

    def _on_readable(self) -> None:
        if self._master_fd is None:
            return
        try:
            chunk = os.read(self._master_fd, 4096)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        if not chunk:
            self._remove_reader()
            self._enqueue(None)
            return
        if not self._first_output_seen:
            self._first_output_seen = True
            if self._on_first_output is not None:
                cb = self._on_first_output
                self._on_first_output = None
                cb()
        self._enqueue(chunk)

    def _enqueue(self, item: bytes | None) -> None:
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            # Drop oldest output chunk under extreme backpressure instead of hanging.
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self._queue.put_nowait(item)
            except asyncio.QueueFull:
                pass

    def _remove_reader(self) -> None:
        if self._master_fd is not None:
            try:
                self._loop.remove_reader(self._master_fd)
            except (ValueError, OSError):
                pass

    def _ensure_writer(self) -> None:
        if not self._writer_registered and self._master_fd is not None and not self._closed:
            try:
                self._loop.add_writer(self._master_fd, self._on_writable)
                self._writer_registered = True
            except (ValueError, OSError):
                self._writer_registered = False

    def _remove_writer(self) -> None:
        if self._writer_registered and self._master_fd is not None:
            try:
                self._loop.remove_writer(self._master_fd)
            except (ValueError, OSError):
                pass
        self._writer_registered = False

    def _on_writable(self) -> None:
        if self._master_fd is None or self._closed or not self._write_buffer:
            self._remove_writer()
            return
        while self._write_buffer:
            try:
                written = os.write(self._master_fd, self._write_buffer)
            except BlockingIOError:
                return
            except OSError:
                self._write_buffer.clear()
                self._remove_writer()
                return
            if written <= 0:
                return
            del self._write_buffer[:written]
        self._remove_writer()

    async def read(self) -> bytes:
        chunk = await self._queue.get()
        return b"" if chunk is None else chunk

    def write(self, data: bytes) -> None:
        if self._master_fd is None or self._closed or not data:
            return
        if self._write_buffer:
            available = MAX_PTY_WRITE_BUFFER - len(self._write_buffer)
            if available > 0:
                self._write_buffer.extend(data[:available])
                self._ensure_writer()
            return
        view = memoryview(data)
        while view:
            try:
                written = os.write(self._master_fd, view)
            except BlockingIOError:
                self._write_buffer.extend(bytes(view[:MAX_PTY_WRITE_BUFFER]))
                self._ensure_writer()
                return
            except OSError:
                return
            if written <= 0:
                self._write_buffer.extend(bytes(view[:MAX_PTY_WRITE_BUFFER]))
                self._ensure_writer()
                return
            view = view[written:]

    def resize(self, cols: int, rows: int) -> None:
        if self._master_fd is None or self._closed:
            return
        try:
            _set_winsize(self._master_fd, cols, rows)
        except OSError:
            return
        if self._process.returncode is None:
            try:
                os.killpg(self._process.pid, signal.SIGWINCH)
            except ProcessLookupError:
                pass

    def returncode(self) -> int | None:
        return self._process.returncode

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._remove_reader()
        self._remove_writer()
        self._write_buffer.clear()
        if self._master_fd is not None:
            fd = self._master_fd
            self._master_fd = None
            try:
                os.close(fd)
            except OSError:
                pass
        if self._process.returncode is None:
            try:
                os.killpg(self._process.pid, signal.SIGHUP)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self._process.wait(), timeout=1.0)
            except TimeoutError:
                try:
                    os.killpg(self._process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await self._process.wait()
        else:
            await self._process.wait()
        if self._on_cleanup is not None:
            cb = self._on_cleanup
            self._on_cleanup = None
            cb()


@dataclass
class _SessionRecord:
    session_id: str
    owner: str
    login_session: str | None
    site_id: str | None
    context: str
    starter: PtyStarter
    cols: int
    rows: int
    ticket_digest: str
    ticket_expires: float
    created: float
    state: str = "pending"
    last_activity: float = 0.0
    pty: PtyHandle | None = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    close_reason: tuple[int, str] | None = None
    tasks: set[asyncio.Task[object]] = field(default_factory=set)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class TerminalService:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        idle_timeout: float = IDLE_TIMEOUT,
        heartbeat_interval: float = HEARTBEAT_INTERVAL,
        ticket_ttl: float = TICKET_TTL,
        auth_timeout: float = AUTH_TIMEOUT,
        global_limit: int = GLOBAL_SESSION_LIMIT,
        owner_limit: int = OWNER_SESSION_LIMIT,
    ) -> None:
        self.clock = clock
        self.idle_timeout = idle_timeout
        self.heartbeat_interval = heartbeat_interval
        self.ticket_ttl = ticket_ttl
        self.auth_timeout = auth_timeout
        self.global_limit = global_limit
        self.owner_limit = owner_limit
        self._sessions: dict[str, _SessionRecord] = {}

    def prune(self) -> None:
        now = self.clock()
        for session_id, record in list(self._sessions.items()):
            if record.state == "pending" and record.ticket_expires <= now:
                self._sessions.pop(session_id, None)
            elif record.state == "closed":
                self._sessions.pop(session_id, None)

    def open(
        self,
        *,
        owner: str,
        context: str,
        starter: PtyStarter,
        cols: int,
        rows: int,
        login_session: str | None = None,
        site_id: str | None = None,
    ) -> dict[str, object]:
        self.prune()
        if len(self._sessions) >= self.global_limit:
            raise TerminalError("terminal_limit")
        owner_count = sum(1 for item in self._sessions.values() if item.owner == owner)
        if owner_count >= self.owner_limit:
            raise TerminalError("terminal_limit")
        now = self.clock()
        session_id = "term-" + secrets.token_hex(16)
        ticket = secrets.token_urlsafe(32)
        self._sessions[session_id] = _SessionRecord(
            session_id=session_id,
            owner=owner,
            login_session=login_session,
            site_id=site_id,
            context=context,
            starter=starter,
            cols=cols,
            rows=rows,
            ticket_digest=_digest(ticket),
            ticket_expires=now + self.ticket_ttl,
            created=now,
            last_activity=now,
        )
        return {
            "session_id": session_id,
            "ticket": ticket,
            "expires_in": int(self.ticket_ttl),
        }

    def _consume_ticket(
        self,
        session_id: str,
        ticket: str,
        *,
        owner: str,
        login_session: str | None = None,
        site_id: str | None = None,
    ) -> _SessionRecord | None:
        self.prune()
        record = self._sessions.get(session_id)
        if record is None or record.state != "pending":
            return None
        if record.owner != owner:
            return None
        if login_session is not None and record.login_session != login_session:
            return None
        if site_id is not None and record.site_id != site_id:
            return None
        if record.ticket_expires <= self.clock():
            self._sessions.pop(session_id, None)
            return None
        if not record.ticket_digest or not secrets.compare_digest(
            record.ticket_digest, _digest(ticket)
        ):
            return None
        record.ticket_digest = ""
        record.state = "active"
        record.last_activity = self.clock()
        return record

    def _trigger_close(self, record: _SessionRecord, ws_code: int, code: str) -> None:
        if record.close_reason is None:
            record.close_reason = (ws_code, code)
        record.cancel_event.set()
        if record.state == "pending":
            record.state = "closed"
            self._sessions.pop(record.session_id, None)

    def close(
        self,
        session_id: str,
        *,
        owner: str,
        login_session: str | None = None,
        site_id: str | None = None,
    ) -> bool:
        self.prune()
        record = self._sessions.get(session_id)
        if record is None or record.owner != owner:
            return False
        if login_session is not None and record.login_session != login_session:
            return False
        if site_id is not None and record.site_id != site_id:
            return False
        self._trigger_close(record, 4410, "session_closed")
        return True

    def invalidate(
        self,
        *,
        owner: str | None = None,
        login_session: str | None = None,
        site_id: str | None = None,
        context: str | None = None,
        ws_code: int = 4403,
        code: str = "terminal_disabled",
    ) -> None:
        for record in list(self._sessions.values()):
            if (
                (owner is None or record.owner == owner)
                and (login_session is None or record.login_session == login_session)
                and (site_id is None or record.site_id == site_id)
                and (context is None or record.context == context)
            ):
                self._trigger_close(record, ws_code, code)

    async def aclose(self) -> None:
        records = list(self._sessions.values())
        for record in records:
            self._trigger_close(record, 4410, "session_closed")
        tasks: list[asyncio.Task[object]] = []
        for record in records:
            tasks.extend(record.tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for record in records:
            if record.pty is not None:
                await record.pty.aclose()
        self._sessions.clear()

    async def _send_error_and_close(self, websocket: WebSocket, ws_code: int, code: str) -> None:
        message = WS_ERROR_MESSAGES.get(code, "터미널 연결이 종료되었습니다.")
        try:
            await websocket.send_json({"type": "error", "code": code, "message": message})
        except Exception:
            pass
        try:
            await websocket.close(code=ws_code)
        except Exception:
            pass

    async def run_websocket(
        self,
        websocket: WebSocket,
        session_id: str,
        *,
        owner: str,
        login_session: str | None = None,
        site_id: str | None = None,
        revalidate: Callable[[], bool] | None = None,
    ) -> None:
        await websocket.accept()
        try:
            raw_auth = await asyncio.wait_for(websocket.receive_text(), timeout=self.auth_timeout)
            payload = json.loads(raw_auth)
        except (TimeoutError, WebSocketDisconnect, ValueError, RuntimeError):
            await self._send_error_and_close(websocket, 4401, "auth_failed")
            return
        if (
            not isinstance(payload, dict)
            or set(payload) != {"type", "ticket"}
            or payload.get("type") != "auth"
            or not isinstance(payload.get("ticket"), str)
            or not payload["ticket"]
        ):
            await self._send_error_and_close(websocket, 4401, "auth_failed")
            return

        record = self._consume_ticket(
            session_id,
            payload["ticket"],
            owner=owner,
            login_session=login_session,
            site_id=site_id,
        )
        if record is None:
            await self._send_error_and_close(websocket, 4401, "auth_failed")
            return

        try:
            if revalidate is not None and not revalidate():
                await self._send_error_and_close(websocket, 4403, "terminal_disabled")
                return
            try:
                handle = await record.starter(record.cols, record.rows)
            except TerminalError as exc:
                await self._send_error_and_close(websocket, 4410, exc.code)
                return
            except Exception:
                await self._send_error_and_close(websocket, 4410, "ssh_unavailable")
                return

            record.pty = handle
            await websocket.send_json({"type": "ready"})

            decoder = codecs.getincrementaldecoder("utf-8")("replace")

            async def pump_pty() -> None:
                while True:
                    chunk = await handle.read()
                    if not chunk:
                        tail = decoder.decode(b"", final=True)
                        if tail:
                            await websocket.send_json({"type": "output", "data": tail})
                        await handle.aclose()
                        try:
                            await websocket.send_json({"type": "exit", "code": handle.returncode()})
                        except Exception:
                            pass
                        try:
                            await websocket.close(code=1000)
                        except Exception:
                            pass
                        return
                    record.last_activity = self.clock()
                    text = decoder.decode(chunk)
                    if text:
                        await websocket.send_json({"type": "output", "data": text})

            async def pump_ws() -> None:
                while True:
                    try:
                        raw = await websocket.receive_text()
                    except WebSocketDisconnect:
                        return
                    if len(raw.encode("utf-8", "surrogatepass")) > INPUT_FRAME_LIMIT * 2:
                        continue
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    kind = msg.get("type")
                    if kind == "input":
                        data = msg.get("data")
                        if isinstance(data, str) and data:
                            encoded = data.encode("utf-8", "surrogatepass")
                            if len(encoded) <= INPUT_FRAME_LIMIT:
                                record.last_activity = self.clock()
                                handle.write(encoded)
                    elif kind == "resize":
                        try:
                            cols, rows = parse_size(msg.get("cols"), msg.get("rows"))
                        except ValueError:
                            continue
                        record.cols, record.rows = cols, rows
                        record.last_activity = self.clock()
                        handle.resize(cols, rows)
                    elif kind == "pong":
                        continue

            async def monitor() -> None:
                while True:
                    try:
                        await asyncio.wait_for(
                            record.cancel_event.wait(), timeout=self.heartbeat_interval
                        )
                        ws_code, err_code = record.close_reason or (4410, "session_closed")
                        await self._send_error_and_close(websocket, ws_code, err_code)
                        return
                    except TimeoutError:
                        pass
                    if revalidate is not None and not revalidate():
                        await self._send_error_and_close(websocket, 4403, "terminal_disabled")
                        return
                    if self.clock() - record.last_activity >= self.idle_timeout:
                        await self._send_error_and_close(websocket, 4408, "idle_timeout")
                        return
                    try:
                        await websocket.send_json({"type": "ping"})
                    except Exception:
                        return

            t_pty = asyncio.create_task(pump_pty())
            t_ws = asyncio.create_task(pump_ws())
            t_mon = asyncio.create_task(monitor())
            record.tasks.update((t_pty, t_ws, t_mon))
            try:
                done, pending = await asyncio.wait(
                    {t_pty, t_ws, t_mon}, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    # Suppress normal WebSocket disconnect exceptions after clean shutdown.
                    task.exception() if not task.cancelled() else None
            except Exception:
                pass
            finally:
                record.tasks.difference_update((t_pty, t_ws, t_mon))
        finally:
            record.state = "closed"
            self._sessions.pop(session_id, None)
            if record.pty is not None:
                await record.pty.aclose()
                record.pty = None
