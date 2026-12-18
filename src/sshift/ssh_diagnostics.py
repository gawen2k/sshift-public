"""Bounded, read-only SSH diagnostics using the user's OpenSSH configuration."""

from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import shlex
import signal
import subprocess
import threading
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

TIMEOUT_SECONDS = 15
STDOUT_LIMIT = 4096
STDERR_LIMIT = 16384

ERRORS: dict[str, tuple[int, str]] = {
    "invalid_target": (400, "SSH 별칭 또는 user@host 형식의 대상을 입력하세요."),
    "invalid_root": (400, "원격 폴더는 .. 없는 절대 경로로 입력하세요. 최대 1,024바이트입니다."),
    "busy": (409, "다른 연결을 진단 중입니다. 완료 후 다시 시도하세요."),
    "ssh_unavailable": (503, "로컬 OpenSSH 실행기를 사용할 수 없습니다. 설치 상태를 확인하세요."),
    "timeout": (504, "연결 진단 시간이 초과되었습니다. 네트워크와 SSH 설정을 확인하세요."),
    "output_limit": (502, "SSH 응답이 제한을 초과했습니다. 로그인 시 출력되는 내용을 확인하세요."),
    "host_key": (
        502,
        "호스트 키를 검증할 수 없습니다. 터미널에서 서버 지문과 known_hosts를 확인하세요.",
    ),
    "authentication": (502, "SSH 인증에 실패했습니다. 기존 SSH 설정과 agent의 키를 확인하세요."),
    "unreachable": (502, "서버에 연결할 수 없습니다. 주소, 포트와 네트워크를 확인하세요."),
    "ssh_failed": (502, "SSH 진단에 실패했습니다. 터미널에서 기존 SSH 설정을 확인하세요."),
    "root_unavailable": (422, "원격 폴더가 없거나 디렉터리에 접근할 수 없습니다."),
    "root_permission": (422, "원격 폴더의 읽기 또는 접근 권한이 없습니다."),
    "root_symlink": (
        422,
        "원격 경로에 심볼릭 링크가 포함되어 있습니다. 실제 폴더 경로를 입력하세요.",
    ),
    "invalid_response": (
        502,
        "원격 폴더를 확인할 수 없습니다. POSIX 셸과 로그인 출력을 확인하세요.",
    ),
    "metrics_unavailable": (
        422,
        "이 서버에서 CPU와 메모리 정보를 읽지 못했습니다. 파일 탐색은 계속 사용할 수 있습니다.",
    ),
}


class DiagnosticError(Exception):
    """Only fixed messages cross the HTTP boundary; never include SSH output."""

    def __init__(self, code: str) -> None:
        self.code = code
        self.status, self.message = ERRORS[code]
        super().__init__(self.message)


def _unsafe_text(value: str) -> bool:
    return any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value)


@dataclass(frozen=True)
class ConnectionRequest:
    target: str
    root: str

    @classmethod
    def parse(cls, data: object) -> ConnectionRequest:
        if not isinstance(data, dict) or set(data) != {"target", "root"}:
            raise ValueError("Invalid request shape")
        target, root = data["target"], data["root"]
        if not isinstance(target, str) or not isinstance(root, str):
            raise ValueError("Expected strings")
        if len(target) > 320 or _unsafe_text(target) or target.count("@") > 1:
            raise DiagnosticError("invalid_target")
        user, separator, host = target.rpartition("@")
        if not separator:
            host = target
        elif not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", user):
            raise DiagnosticError("invalid_target")
        if ":" in host:
            if host.startswith("[") != host.endswith("]"):
                raise DiagnosticError("invalid_target")
            try:
                # Literal IPv6 is passed without brackets; ports belong in SSH config.
                ipaddress.IPv6Address(host.removeprefix("[").removesuffix("]"))
            except ValueError:
                raise DiagnosticError("invalid_target") from None
            if "%" in host:
                raise DiagnosticError("invalid_target")
            host = host.removeprefix("[").removesuffix("]")
            target = f"{user}@{host}" if separator else host
        elif not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}", host):
            raise DiagnosticError("invalid_target")
        if not root.startswith("/") or _unsafe_text(root) or len(root.encode()) > 1024:
            raise DiagnosticError("invalid_root")
        components = [component for component in root.split("/") if component]
        if any(component in {".", ".."} for component in components):
            raise DiagnosticError("invalid_root")
        return cls(target, "/" + "/".join(components))


# Each prefix is checked before cd, and the physical path must still match afterwards.
# This diagnostic does not provide a durable sandbox for future file operations.
ROOT_SCRIPT = """set -f
unset CDPATH
LC_ALL=C
export LC_ALL
root=$1
current=/
remaining=${root#/}
while [ -n "$remaining" ]; do
    component=${remaining%%/*}
    if [ "$remaining" = "$component" ]; then
        remaining=
    else
        remaining=${remaining#*/}
    fi
    if [ "$current" = / ]; then current="/$component"; else current="$current/$component"; fi
    [ ! -L "$current" ] || exit 44
    [ -d "$current" ] || exit 41
done
[ -d "$root" ] || exit 41
[ -r "$root" ] && [ -x "$root" ] || exit 42
cd -P "$root" 2>/dev/null || exit 42
physical=$(pwd -P) || exit 43
[ "$physical" = "$root" ] || exit 44
printf 'SSHIFT_ROOT_V1\\000%s\\000' "$physical"
"""


def ssh_command(connection: ConnectionRequest, remote_command: str | None = None) -> list[str]:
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
        "RemoteCommand=none",
        "SessionType=default",
        "LogLevel=ERROR",
    )
    command = ["ssh", "-T", "-n"]
    for option in options:
        command.extend(("-o", option))
    command.extend(
        (
            "--",
            connection.target,
            remote_command
            if remote_command is not None
            else f"/bin/sh -c {shlex.quote(ROOT_SCRIPT)} sshift-root {shlex.quote(connection.root)}",
        )
    )
    return command


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: bytes
    stderr: bytes


async def _read_limited(reader: asyncio.StreamReader, limit: int) -> bytes:
    output = bytearray()
    while chunk := await reader.read(1024):
        if len(output) + len(chunk) > limit:
            raise DiagnosticError("output_limit")
        output.extend(chunk)
    return bytes(output)


async def run_ssh(command: list[str], *, stdout_limit: int = STDOUT_LIMIT) -> CommandResult:
    process: asyncio.subprocess.Process | None = None
    tasks: list[asyncio.Task[bytes] | asyncio.Task[int]] = []
    completed = False
    environment = dict(os.environ, LC_ALL="C", LANG="C", SSH_ASKPASS_REQUIRE="never")
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                env=environment,
                limit=4096,
            )
            assert process.stdout is not None and process.stderr is not None
            stdout_task = asyncio.create_task(_read_limited(process.stdout, stdout_limit))
            stderr_task = asyncio.create_task(_read_limited(process.stderr, STDERR_LIMIT))
            wait_task = asyncio.create_task(process.wait())
            tasks.extend((stdout_task, stderr_task, wait_task))
            stdout, stderr, returncode = await asyncio.gather(stdout_task, stderr_task, wait_task)
            completed = True
            return CommandResult(returncode, stdout, stderr)
    except TimeoutError:
        raise DiagnosticError("timeout") from None
    except OSError:
        raise DiagnosticError("ssh_unavailable") from None
    finally:
        if process is not None:
            if not completed:
                # Also stop ProxyCommand children holding pipes after the SSH parent exits.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await process.wait()


def ssh_failure(result: CommandResult) -> DiagnosticError:
    if result.returncode != 255:
        return DiagnosticError(
            {41: "root_unavailable", 42: "root_permission", 44: "root_symlink"}.get(
                result.returncode, "invalid_response"
            )
        )
    output = result.stderr.lower()
    if any(
        text in output
        for text in (b"host key verification failed", b"host identification has changed")
    ):
        return DiagnosticError("host_key")
    if b"permission denied" in output or b"authentication failed" in output:
        return DiagnosticError("authentication")
    if any(text in output for text in (b"timed out", b"connection timeout")):
        return DiagnosticError("timeout")
    if any(
        text in output
        for text in (
            b"could not resolve hostname",
            b"connection refused",
            b"no route to host",
            b"network is unreachable",
        )
    ):
        return DiagnosticError("unreachable")
    return DiagnosticError("ssh_failed")


CommandRunner = Callable[[list[str]], Awaitable[CommandResult]]


class DiagnosticService:
    def __init__(self, runner: CommandRunner = run_ssh, slot: threading.Lock | None = None) -> None:
        self._runner = runner
        self._slot = slot if slot is not None else threading.Lock()

    async def diagnose(self, connection: ConnectionRequest) -> str:
        if not self._slot.acquire(blocking=False):
            raise DiagnosticError("busy")
        try:
            result = await self._runner(ssh_command(connection))
            if result.returncode != 0:
                raise ssh_failure(result)
            expected = b"SSHIFT_ROOT_V1\0" + connection.root.encode() + b"\0"
            if result.stdout != expected:
                raise DiagnosticError("invalid_response")
            return connection.root
        finally:
            self._slot.release()
