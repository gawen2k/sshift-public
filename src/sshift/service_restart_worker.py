"""Complete a queued SSHIFT restart outside the service being restarted."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep
from zoneinfo import ZoneInfo

from sshift import service_control
from sshift.dev_runtime import (
    exclusive_lock,
    public_authority,
    read_health,
    restart_workspace,
    state_directory,
    write_private_json,
)


def _matches_worker(identity: service_control.ServiceIdentity) -> bool:
    root = Path(identity.root)
    package = Path(__file__).resolve().parent
    expected_package = (
        package == root / "src/sshift"
        if identity.mode == "workspace"
        else package.is_relative_to(root / ".venv")
    )
    return (
        identity.uid == os.getuid()
        and Path.cwd().resolve() == root
        and Path(sys.prefix).resolve() == root / ".venv"
        and expected_package
    )


def restart_runtime(
    identity: service_control.ServiceIdentity, *, timeout: float = 30, pause: float = 0.5
) -> None:
    """Restart a verified existing runtime without selecting or publishing sources."""
    if service_control.service_identity(check_process=False) != identity:
        raise RuntimeError("재시작 요청 뒤 서비스 실행 설정이 변경됐습니다.")
    for executable in (service_control.SUDO, service_control.SYSTEMCTL):
        service_control._trusted_root_file(Path(executable))
    authority = public_authority(
        os.environ.get("SSHIFT_PUBLIC_ORIGIN", "https://sshift.example.com")
    )
    subprocess.run(
        [service_control.SUDO, "-n", service_control.SYSTEMCTL, "restart", service_control.UNIT],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        try:
            current = service_control.service_identity(check_process=False)
            health = read_health(authority, identity.port)
            if (
                current.pid != identity.pid
                and replace(current, pid=identity.pid) == identity
                and health.get("status") == "ok"
                and health.get("service") == "sshift"
            ):
                return
        except (OSError, ValueError, RuntimeError):
            pass
        sleep(min(pause, max(0, deadline - monotonic())))
    raise RuntimeError("재시작한 SSHIFT 서비스의 상태를 확인하지 못했습니다.")


def run(job_id: str) -> int:
    if service_control.JOB_ID.fullmatch(job_id) is None:
        return 2
    accepted = False
    try:
        state = state_directory()
        path = service_control._job_path(state, job_id)
        with exclusive_lock(state / "service-restart.lock"):
            job = service_control.read_restart_job(state, job_id)
            configuration = job.get("configuration")
            accepted = job.get("state") == "pending"
            identity = service_control.service_identity(check_process=False)
            if (
                job.get("state") != "pending"
                or configuration != asdict(identity)
                or identity.privilege_blocked
                or not _matches_worker(identity)
            ):
                raise RuntimeError("재시작 요청의 서비스 실행 설정을 확인하지 못했습니다.")
            write_private_json(path, {"job": job_id, "state": "running"})
            release = ""
            if identity.mode == "workspace":
                release = restart_workspace(
                    Path(identity.root), state_dir=state, port=identity.port
                )
            else:
                restart_runtime(identity)
            result: dict[str, object] = {
                "job": job_id,
                "state": "success",
                "checked_at": datetime.now(ZoneInfo("Asia/Seoul")).isoformat(timespec="seconds"),
            }
            if release:
                result["release"] = release
            write_private_json(path, result)
            return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        if accepted:
            try:
                write_private_json(
                    path,
                    {
                        "job": job_id,
                        "state": "failed",
                        "message": "SSHIFT 서비스 재시작에 실패했습니다. 운영 실행 설정과 재시작 권한을 확인하세요.",
                    },
                )
            except OSError:
                pass
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_id")
    return run(parser.parse_args().job_id)


if __name__ == "__main__":
    raise SystemExit(main())
