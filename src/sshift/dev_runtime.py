"""Run the clean dev checkout without archiving or building a release."""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from http.client import HTTPConnection
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

UNIT = "sshift.service"
SHA = re.compile(r"[0-9a-f]{40}\Z")
_GIT_MARKERS = ("index.lock", "MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD")


def health_payload() -> dict[str, str]:
    """Report the process startup identity. This is not a quality-check result."""
    payload = {"status": "ok", "service": "sshift"}
    release = os.environ.get("SSHIFT_RELEASE", "")
    if (
        os.environ.get("SSHIFT_RUNTIME") == "workspace"
        and os.environ.get("SSHIFT_ENVIRONMENT") == "dev"
        and SHA.fullmatch(release) is not None
    ):
        payload["environment"] = "dev"
        payload["runtime"] = "workspace"
        payload["release"] = release
    return payload


def _git(repo: Path, *args: str) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], text=True, timeout=10
        ).strip()
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("dev 워크스페이스를 확인하지 못했습니다.") from exc


def workspace_revision(repo: Path) -> str:
    """Read the selected checkout without fetching or changing Git state."""
    repo = repo.resolve()
    if Path(_git(repo, "rev-parse", "--show-toplevel")).resolve() != repo:
        raise ValueError("dev 워크스페이스의 저장소 루트가 다릅니다.")
    if _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD") != "dev":
        raise ValueError("개발 서비스는 dev 브랜치의 워크스페이스에서 실행해야 합니다.")
    if _git(repo, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("dev 워크스페이스에 미커밋 변경이 있습니다. 변경을 보존하고 정리하세요.")
    for name in _GIT_MARKERS:
        path = Path(_git(repo, "rev-parse", "--git-path", name))
        if not path.is_absolute():
            path = repo / path
        if path.exists():
            raise RuntimeError("dev 워크스페이스에서 다른 Git 작업이 진행 중입니다.")
    revision = _git(repo, "rev-parse", "HEAD")
    if SHA.fullmatch(revision) is None:
        raise ValueError("dev HEAD가 커밋 SHA가 아닙니다.")
    return revision


def _manager_env() -> dict[str, str]:
    manager = os.environ.get("PYTHON_STORE_MANAGER", "").strip()
    if not manager or any(char in manager for char in "\r\n\0"):
        raise RuntimeError("PYTHON_STORE_MANAGER에 공용 관리 도구 경로를 지정하세요.")
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    return environment


def verify_workspace(repo: Path) -> str:
    """Verify the existing shared editable view; never replace it or run pytest."""
    repo = repo.resolve()
    revision = workspace_revision(repo)
    python = repo / ".venv" / "bin" / "python"
    script = repo / "scripts" / "setup_python.py"
    if not python.is_file() or not os.access(python, os.X_OK) or not script.is_file():
        raise RuntimeError("dev 워크스페이스의 공용 Python과 editable 소스로 실행해야 합니다.")
    result = subprocess.run(
        [str(python), str(script), "--project", str(repo), "--profile", "dev", "--verify"],
        capture_output=True,
        text=True,
        timeout=120,
        env=_manager_env(),
        check=False,
    )
    if result.returncode:
        detail = result.stderr.strip().splitlines()
        message = detail[-1][:300] if detail else "failed"
        raise RuntimeError(f"공용 환경 확인에 실패했습니다. {message}")
    if workspace_revision(repo) != revision:
        raise RuntimeError("환경 확인 중 dev가 변경됐습니다. 재시작을 다시 요청하세요.")
    return revision


def _has_argument(text: str, path: str) -> bool:
    return re.search(r"(?:^|[\s=])" + re.escape(path) + r"(?=[\s;]|$)", text) is not None


def require_workspace_service(repo: Path) -> None:
    result = subprocess.run(
        ["systemctl", "show", UNIT, "--property=ExecStart", "--value"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode:
        raise RuntimeError("dev 서비스에 워크스페이스 실행 설정을 먼저 설치해야 합니다.")
    root = repo.resolve()
    launcher = str(root / "scripts" / "dev_workspace_server.py")
    python = str(root / ".venv" / "bin" / "python")
    if not _has_argument(result.stdout, launcher) or not _has_argument(result.stdout, python):
        raise RuntimeError("dev 서비스에 워크스페이스 실행 설정을 먼저 설치해야 합니다.")


def state_directory() -> Path:
    raw = os.environ.get("SSHIFT_STATE_DIR", "/var/lib/sshift")
    path = Path(raw)
    if not raw.strip() or not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise RuntimeError("SSHIFT 상태 디렉터리를 확인하세요.")
    return path.resolve()


def public_authority(origin: str) -> str:
    parsed = urlsplit(origin)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError("웹 공개 주소를 확인하세요.")
    return parsed.netloc


def read_health(authority: str, port: int) -> dict[str, Any]:
    if not 1 <= port <= 65535:
        raise RuntimeError("서비스 포트를 확인하세요.")
    connection = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request(
            "GET",
            "/api/health",
            headers={"Host": authority, "X-Forwarded-Proto": "https", "Accept": "application/json"},
        )
        response = connection.getresponse()
        body = response.read(65536)
        if response.status != 200:
            raise OSError(f"health {response.status}")
    finally:
        connection.close()
    health = json.loads(body)
    if not isinstance(health, dict):
        raise ValueError("health")
    return health


def workspace_health(health: object, revision: str) -> bool:
    return (
        isinstance(health, dict)
        and health.get("status") == "ok"
        and health.get("service") == "sshift"
        and health.get("environment") == "dev"
        and health.get("runtime") == "workspace"
        and health.get("release") == revision
    )


def wait_for_workspace(
    revision: str,
    *,
    authority: str,
    port: int,
    timeout: float = 30,
    pause: float = 0.5,
) -> dict[str, Any]:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        try:
            health = read_health(authority, port)
            if workspace_health(health, revision):
                return health
        except (OSError, ValueError, json.JSONDecodeError):
            pass
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        sleep(min(pause, remaining))
    raise RuntimeError("재시작한 dev 워크스페이스의 상태를 확인하지 못했습니다.")


def write_private_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)


def create_private_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(path, 0o600)


def note_runtime(state_dir: Path, *, status: str, revision: str, detail: str = "") -> None:
    """Record the operating observation. It does not clear earlier check failures."""
    if status not in {"ok", "failed"}:
        raise ValueError(status)
    payload: dict[str, object] = {
        "status": status,
        "service": "sshift",
        "environment": "dev",
        "runtime": "workspace",
        "release": revision,
        "checked_at": datetime.now(ZoneInfo("Asia/Seoul")).isoformat(timespec="seconds"),
    }
    if detail:
        payload["detail"] = detail[:300]
    write_private_json(state_dir / "workspace-runtime.json", payload)


@contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(
        path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(descriptor)
        raise RuntimeError("다른 dev 재시작이 진행 중입니다.") from exc
    try:
        yield
    finally:
        os.close(descriptor)


def restart_workspace(
    repo: Path,
    *,
    state_dir: Path | None = None,
    origin: str | None = None,
    port: int = 8766,
    timeout: float = 30,
    pause: float = 0.5,
) -> str:
    """Restart the configured dev workspace and preserve its sources and Python view."""
    repo = repo.resolve()
    state = state_dir or state_directory()
    authority = public_authority(
        origin or os.environ.get("SSHIFT_PUBLIC_ORIGIN", "https://sshift.example.com")
    )
    restarted = False
    revision = ""
    try:
        with exclusive_lock(state / "workspace-restart.lock"):
            require_workspace_service(repo)
            revision = verify_workspace(repo)
            if workspace_revision(repo) != revision:
                raise RuntimeError("재시작 전에 dev가 변경됐습니다.")
            try:
                subprocess.run(
                    ["sudo", "-n", "systemctl", "restart", UNIT], check=True, timeout=60
                )
            except subprocess.CalledProcessError as exc:
                raise RuntimeError(
                    f"서비스 재시작 명령이 실패했습니다. (exit {exc.returncode})"
                ) from exc
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("서비스 재시작 명령 시간이 초과되었습니다.") from exc
            restarted = True
            wait_for_workspace(
                revision, authority=authority, port=port, timeout=timeout, pause=pause
            )
            note_runtime(state, status="ok", revision=revision)
            return revision
    except Exception as exc:
        if restarted:
            try:
                note_runtime(state, status="failed", revision=revision, detail=str(exc))
            except OSError:
                pass
        raise
