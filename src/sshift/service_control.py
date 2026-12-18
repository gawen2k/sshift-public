"""Restart only the fixed systemd service hosting this SSHIFT process."""

from __future__ import annotations

import json
import os
import pwd
import re
import shlex
import stat
import subprocess
import sys
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from sshift.dev_runtime import create_private_json, public_authority, write_private_json

UNIT = "sshift.service"
JOB_ID = re.compile(r"[0-9a-f]{32}\Z")
SYSTEMCTL = "/usr/bin/systemctl"
SUDO = "/usr/bin/sudo"
SYSTEMD_RUN = "/usr/bin/systemd-run"
_PROPERTIES = (
    "Id",
    "MainPID",
    "ControlGroup",
    "User",
    "WorkingDirectory",
    "ExecStart",
    "FragmentPath",
    "DropInPaths",
    "NoNewPrivileges",
    "RestrictSUIDSGID",
)
UNAVAILABLE = "현재 SSHIFT 서비스의 실행 설정을 확인하세요."


@dataclass(frozen=True)
class ServiceIdentity:
    root: str
    mode: str
    pid: int
    cgroup: str
    uid: int
    port: int
    privilege_blocked: bool
    manager: str = ""
    store: str = ""


def _trusted_root_file(path: Path) -> None:
    try:
        info = path.lstat()
        if not path.is_absolute() or not stat.S_ISREG(info.st_mode) or info.st_uid != 0:
            raise RuntimeError(UNAVAILABLE)
        if info.st_mode & 0o022:
            raise RuntimeError(UNAVAILABLE)
        if str(path) in {SYSTEMCTL, SUDO, SYSTEMD_RUN} and not info.st_mode & 0o111:
            raise RuntimeError(UNAVAILABLE)
        for parent in path.parents:
            item = parent.lstat()
            if not stat.S_ISDIR(item.st_mode) or item.st_uid != 0 or item.st_mode & 0o022:
                raise RuntimeError(UNAVAILABLE)
    except OSError as exc:
        raise RuntimeError(UNAVAILABLE) from exc


def _service_properties() -> dict[str, str]:
    _trusted_root_file(Path(SYSTEMCTL))
    command = [SYSTEMCTL, "show", UNIT, *[f"--property={key}" for key in _PROPERTIES]]
    result = subprocess.run(command, capture_output=True, text=True, timeout=3, check=False)
    if result.returncode:
        raise RuntimeError(UNAVAILABLE)
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if values.get("Id") != UNIT or set(values) != set(_PROPERTIES):
        raise RuntimeError(UNAVAILABLE)
    _trusted_root_file(Path(values["FragmentPath"]))
    for path in shlex.split(values["DropInPaths"]):
        _trusted_root_file(Path(path))
    return values


def _cgroup(pid: int) -> str:
    # This deployment uses systemd's unified cgroup hierarchy.
    lines = Path(f"/proc/{pid}/cgroup").read_text(encoding="ascii").splitlines()
    groups = [line[3:] for line in lines if line.startswith("0::")]
    if len(groups) != 1:
        raise RuntimeError(UNAVAILABLE)
    return groups[0]


def _process_uid(pid: int) -> int:
    return Path(f"/proc/{pid}").stat().st_uid


def _systemd_available() -> bool:
    return os.name == "posix" and Path("/run/systemd/system").is_dir()


def service_identity(*, check_process: bool = True) -> ServiceIdentity:
    """Bind runtime/workspace, UID and process membership to a root-installed unit."""
    try:
        if not _systemd_available():
            raise RuntimeError(UNAVAILABLE)
        values = _service_properties()
        pid = int(values["MainPID"])
        group = values["ControlGroup"]
        uid = pwd.getpwnam(values["User"]).pw_uid
        root = Path(values["WorkingDirectory"])
        if not root.is_absolute() or not root.is_dir() or pid <= 0:
            raise RuntimeError(UNAVAILABLE)
        root = root.resolve()
        if group != f"/system.slice/{UNIT}" or _cgroup(pid) != group:
            raise RuntimeError(UNAVAILABLE)
        if _process_uid(pid) != uid:
            raise RuntimeError(UNAVAILABLE)
        match = re.search(r"argv\[\]=(.*?) ;", values["ExecStart"])
        if match is None:
            raise RuntimeError(UNAVAILABLE)
        argv = shlex.split(match[1])
        launch = argv
        mode = "workspace"
        manager = store = ""
        if "--" in argv:
            boundary = argv.index("--")
            prefix = argv[:boundary]
            if (
                len(prefix) != 8
                or not Path(prefix[0]).is_absolute()
                or prefix[1] != "--store"
                or not Path(prefix[2]).is_absolute()
                or prefix[3:] != ["run", "--project", ".", "--profile", "runtime"]
            ):
                raise RuntimeError(UNAVAILABLE)
            launch = argv[boundary + 1 :]
            mode = "runtime"
            manager, store = prefix[0], prefix[2]
        if mode == "workspace":
            expected = [
                str(Path(values["WorkingDirectory"]) / ".venv/bin/python"),
                str(Path(values["WorkingDirectory"]) / "scripts/dev_workspace_server.py"),
            ]
            if launch[:2] != expected:
                raise RuntimeError(UNAVAILABLE)
            tail = launch[2:]
        else:
            if launch[:3] != [".venv/bin/python", "-m", "sshift"]:
                raise RuntimeError(UNAVAILABLE)
            tail = launch[3:]
        if len(tail) != 4 or tail[:3] != ["--mode", "hosted", "--port"]:
            raise RuntimeError(UNAVAILABLE)
        port = int(tail[3])
        if not 1 <= port <= 65535:
            raise RuntimeError(UNAVAILABLE)
        if check_process:
            package = Path(__file__).resolve().parent
            if uid != os.getuid() or _cgroup(os.getpid()) != group:
                raise RuntimeError(UNAVAILABLE)
            if Path.cwd().resolve() != root or Path(sys.prefix).resolve() != root / ".venv":
                raise RuntimeError(UNAVAILABLE)
            if mode == "workspace":
                if package != root / "src/sshift":
                    raise RuntimeError(UNAVAILABLE)
                if (
                    os.environ.get("SSHIFT_RUNTIME") != "workspace"
                    or os.environ.get("SSHIFT_ENVIRONMENT") != "dev"
                ):
                    raise RuntimeError(UNAVAILABLE)
            elif not package.is_relative_to(root / ".venv") or package.name != "sshift":
                raise RuntimeError(UNAVAILABLE)
        return ServiceIdentity(
            str(root),
            mode,
            pid,
            group,
            uid,
            port,
            values["NoNewPrivileges"] != "no" or values["RestrictSUIDSGID"] != "no",
            manager,
            store,
        )
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(UNAVAILABLE) from exc


def workspace_root() -> Path:
    """Compatibility API: return the verified running service's launch root."""
    return Path(service_identity().root)


def current_unit() -> str | None:
    try:
        service_identity()
    except RuntimeError:
        return None
    return UNIT


def _job_path(state_dir: Path, job_id: str) -> Path:
    if JOB_ID.fullmatch(job_id) is None:
        raise ValueError("유효하지 않은 재시작 작업입니다.")
    if not state_dir.is_absolute() or state_dir.is_symlink() or not state_dir.is_dir():
        raise ValueError("유효하지 않은 재시작 작업입니다.")
    folder = state_dir / "service-restarts"
    for path in (state_dir, folder):
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("유효하지 않은 재시작 작업입니다.")
    return folder / f"{job_id}.json"


def read_restart_job(state_dir: Path, job_id: str) -> dict[str, object]:
    path = _job_path(state_dir, job_id)
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("유효하지 않은 재시작 작업입니다.")
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as exc:
        raise ValueError("유효하지 않은 재시작 작업입니다.") from exc
    if not isinstance(value, dict) or value.get("job") != job_id:
        raise ValueError("유효하지 않은 재시작 작업입니다.")
    return value


def restart_status(state_dir: Path, job_id: str) -> dict[str, object]:
    value = read_restart_job(state_dir, job_id)
    allowed = {"job", "state", "release", "message"}
    return {key: item for key, item in value.items() if key in allowed}


def _environment_argument(name: str, value: str) -> str:
    if not value or any(char in value for char in "\r\n\0"):
        raise RuntimeError("재시작 작업을 시작하지 못했습니다.")
    return f"--setenv={name}={value}"


def start_restart(
    state_dir: Path,
    repo: Path,
    *,
    defer: Callable[[Callable[[], None]], object] | None = None,
) -> str:
    """Queue a fixed, unprivileged module worker outside the application unit."""
    identity = service_identity()
    if repo.resolve() != Path(identity.root):
        raise RuntimeError(UNAVAILABLE)
    if identity.privilege_blocked:
        raise RuntimeError("SSHIFT 서비스 재시작 권한을 운영 설정에서 확인하세요.")
    for executable in (SUDO, SYSTEMD_RUN):
        _trusted_root_file(Path(executable))
    origin = os.environ.get("SSHIFT_PUBLIC_ORIGIN", "https://sshift.example.com")
    public_authority(origin)
    environment = {
        "SSHIFT_STATE_DIR": str(state_dir),
        "SSHIFT_PUBLIC_ORIGIN": origin,
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if identity.mode == "workspace":
        manager = os.environ.get("PYTHON_STORE_MANAGER", "").strip()
        if not manager:
            raise RuntimeError("PYTHON_STORE_MANAGER에 공용 관리 도구 경로를 지정하세요.")
        environment["PYTHON_STORE_MANAGER"] = manager
        if os.environ.get("PYTHON_STORE_ROOT", "").strip():
            environment["PYTHON_STORE_ROOT"] = os.environ["PYTHON_STORE_ROOT"]
    job_id = uuid.uuid4().hex
    status_path = _job_path(state_dir, job_id)
    worker = [
        str(Path(identity.root) / ".venv/bin/python"),
        "-m",
        "sshift.service_restart_worker",
        job_id,
    ]
    if identity.mode == "runtime":
        # Keep a separate lease on the installed view while the application's
        # manager process exits and the restarted process acquires its new lease.
        if not identity.manager or not identity.store:
            raise RuntimeError(UNAVAILABLE)
        worker = [
            identity.manager,
            "--store",
            identity.store,
            "run",
            "--project",
            ".",
            "--profile",
            "runtime",
            "--",
            *worker,
        ]
    command = [
        SUDO,
        "-n",
        SYSTEMD_RUN,
        "--collect",
        "--service-type=exec",
        f"--unit=sshift-restart-{job_id}",
        f"--uid={identity.uid}",
        f"--working-directory={identity.root}",
        "--property=RuntimeMaxSec=15min",
        *[_environment_argument(key, value) for key, value in environment.items()],
        *worker,
    ]
    create_private_json(
        status_path, {"job": job_id, "state": "pending", "configuration": asdict(identity)}
    )

    def launch() -> None:
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=15, check=False
            )
            if result.returncode:
                raise RuntimeError("재시작 작업을 시작하지 못했습니다.")
        except (OSError, subprocess.TimeoutExpired, RuntimeError):
            try:
                write_private_json(
                    status_path,
                    {
                        "job": job_id,
                        "state": "failed",
                        "message": "SSHIFT 서비스 재시작 권한을 확인하세요.",
                    },
                )
            except OSError:
                # The already-sent response cannot be replaced if state storage
                # becomes unavailable; polling will report an unknown outcome.
                pass
            if defer is None:
                raise RuntimeError("SSHIFT 서비스 재시작 권한을 확인하세요.") from None

    if defer is None:
        launch()
    else:
        defer(launch)
    return job_id
