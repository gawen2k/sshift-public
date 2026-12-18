"""Settings restart stays inside the admin session and does not call the live unit."""

import json
import os
import pwd
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from sshift import service_control, service_restart_worker
from sshift.dev_runtime import write_private_json
from sshift.ssh_diagnostics import CommandResult
from sshift.web_app import create_app
from sshift.web_auth import COOKIE

ORIGIN = "https://sshift.example.com"


@pytest.fixture
def hosted(web, monkeypatch):
    def unavailable():
        raise RuntimeError(service_control.UNAVAILABLE)

    monkeypatch.setattr(service_control, "_service_properties", unavailable)
    app = create_app(web.settings, sender=web.mail, clock=lambda: web.now[0])
    runner = AsyncMock(return_value=CommandResult(0, b"", b""))
    app.state.browser.connector.run = runner
    with TestClient(app, base_url=ORIGIN) as client:
        yield client, app, runner


@pytest.fixture
def identity(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    root.mkdir()
    value = service_control.ServiceIdentity(
        str(root),
        "runtime",
        123,
        "/system.slice/sshift.service",
        os.getuid(),
        8766,
        False,
        "/opt/py-store",
        "/opt/python-store",
    )
    monkeypatch.setattr(service_control, "service_identity", lambda **kwargs: value)
    monkeypatch.setattr(service_control, "_trusted_root_file", lambda path: None)
    monkeypatch.setattr(service_restart_worker, "sleep", lambda seconds: None)
    return value


def test_start_restart_queues_worker_without_switching_release(
    tmp_path, monkeypatch: pytest.MonkeyPatch, identity
) -> None:
    monkeypatch.setenv("PYTHON_STORE_MANAGER", "/opt/py-store")
    monkeypatch.setenv("PYTHON_STORE_ROOT", "/opt/python-store")
    with pytest.raises(RuntimeError, match="설정"):
        service_control.start_restart(tmp_path, tmp_path)
    assert not (tmp_path / "service-restarts").exists()
    seen: dict[str, list[str]] = {}

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen["command"] = command
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(service_control.subprocess, "run", run)
    job = service_control.start_restart(tmp_path, Path(identity.root))
    assert service_control.JOB_ID.fullmatch(job)
    command = seen["command"]
    assert command[:3] == [service_control.SUDO, "-n", service_control.SYSTEMD_RUN]
    assert "systemctl" not in command
    assert command[-3:] == ["-m", "sshift.service_restart_worker", job]
    assert f"--uid={os.getuid()}" in command
    assert "--profile" in command and "runtime" in command
    assert not any("scripts" in item for item in command)
    assert "--expected-revision" not in command
    assert not any("PYTHON_STORE_MANAGER" in item for item in command)
    status = json.loads((tmp_path / "service-restarts" / f"{job}.json").read_text(encoding="utf-8"))
    assert status == {"job": job, "state": "pending", "configuration": asdict(identity)}
    assert service_control.restart_status(tmp_path, job) == {"job": job, "state": "pending"}

    def fail(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, "", "denied")

    monkeypatch.setattr(service_control.subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="권한"):
        service_control.start_restart(tmp_path, Path(identity.root))


def test_restart_api_is_admin_only_and_refuses_a_missing_unit(monkeypatch, web, hosted) -> None:
    monkeypatch.delenv("SSHIFT_RUNTIME", raising=False)
    monkeypatch.delenv("SSHIFT_ENVIRONMENT", raising=False)
    client, app, runner = hosted
    assert (
        client.post("/api/service/restart", json={}, headers={"Origin": ORIGIN}).status_code == 401
    )
    token, user = web.signup("user@example.com")
    client.cookies.set(COOKIE, token, domain="sshift.example.com", path="/")
    headers = {"Origin": ORIGIN, "X-SSHIFT-CSRF": user.csrf}
    assert client.post("/api/service/restart", json={}, headers=headers).status_code == 403
    assert client.get(f"/api/service/restarts/{'ab' * 16}", headers=headers).status_code == 403
    admin_token, admin = web.signup("admin@example.com")
    client.cookies.set(COOKIE, admin_token, domain="sshift.example.com", path="/")
    admin_headers = {"Origin": ORIGIN, "X-SSHIFT-CSRF": admin.csrf}
    refused = client.post("/api/service/restart", json={}, headers=admin_headers)
    assert refused.status_code == 409
    assert "설정" in refused.json()["message"]
    assert (
        client.post("/api/service/restart", json={}, headers={"Origin": ORIGIN}).status_code == 403
    )
    missing = client.get(f"/api/service/restarts/{'cd' * 16}", headers=admin_headers)
    assert missing.status_code == 404
    job = "ef" * 16
    folder = web.settings.state_dir / "service-restarts"
    folder.mkdir(mode=0o700)
    write_private_json(
        folder / f"{job}.json", {"job": job, "state": "success", "release": "a" * 40}
    )
    found = client.get(f"/api/service/restarts/{job}", headers=admin_headers)
    assert found.status_code == 200
    assert found.json()["state"] == "success"
    assert client.get("/api/service/restarts/not-a-job", headers=admin_headers).status_code == 400
    runner.assert_not_awaited()
    del app


@pytest.fixture
def runtime_properties(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    root.mkdir()
    values = {
        "Id": service_control.UNIT,
        "MainPID": "123",
        "User": pwd.getpwuid(os.getuid()).pw_name,
        "ControlGroup": "/system.slice/sshift.service",
        "WorkingDirectory": str(root),
        "ExecStart": "{ path=/opt/py-store ; argv[]=/opt/py-store --store /opt/python-store run --project . --profile runtime -- .venv/bin/python -m sshift --mode hosted --port 8766 ; }",
        "FragmentPath": "/etc/systemd/system/sshift.service",
        "DropInPaths": "",
        "NoNewPrivileges": "no",
        "RestrictSUIDSGID": "no",
    }
    monkeypatch.setattr(service_control, "_systemd_available", lambda: True)
    monkeypatch.setattr(service_control, "_service_properties", lambda: values)
    monkeypatch.setattr(service_control, "_process_uid", lambda pid: os.getuid())
    monkeypatch.setattr(service_control, "_cgroup", lambda pid: values["ControlGroup"])
    monkeypatch.setattr(
        service_control,
        "__file__",
        str(root / ".venv/lib/python3.12/site-packages/sshift/service_control.py"),
    )
    monkeypatch.setattr(sys, "prefix", str(root / ".venv"))
    monkeypatch.chdir(root)
    return values


def test_runtime_identity_accepts_app_child_of_manager(runtime_properties):
    value = service_control.service_identity()
    assert value.mode == "runtime" and value.pid == 123
    assert value.pid != os.getpid()
    assert service_control.workspace_root() == Path(runtime_properties["WorkingDirectory"])
    assert service_control.current_unit() == service_control.UNIT


@pytest.mark.parametrize("change", ["cgroup", "root", "module", "unit", "uid"])
def test_runtime_identity_rejects_foreign_process(runtime_properties, monkeypatch, change):
    if change == "cgroup":
        monkeypatch.setattr(service_control, "_cgroup", lambda pid: "/system.slice/other.service")
    elif change == "root":
        monkeypatch.setattr(sys, "prefix", "/different/.venv")
    elif change == "module":
        runtime_properties["ExecStart"] = runtime_properties["ExecStart"].replace(
            "-m sshift", "-m other"
        )
    elif change == "unit":
        runtime_properties["ControlGroup"] = "/system.slice/other.service"
    else:
        monkeypatch.setattr(service_control, "_process_uid", lambda pid: os.getuid() + 1)
    with pytest.raises(RuntimeError, match="실행 설정"):
        service_control.service_identity()
    assert service_control.current_unit() is None


def test_identity_rejects_untrusted_system_runner(tmp_path):
    executable = tmp_path / "systemctl"
    executable.write_text("untrusted", encoding="utf-8")
    with pytest.raises(RuntimeError):
        service_control._trusted_root_file(executable)


def test_workspace_queue_preserves_manager_contract(tmp_path, monkeypatch, identity):
    workspace = replace(identity, mode="workspace")
    monkeypatch.setattr(service_control, "service_identity", lambda **kwargs: workspace)
    monkeypatch.setenv("PYTHON_STORE_MANAGER", "/opt/py-store")
    commands = []
    monkeypatch.setattr(
        service_control.subprocess,
        "run",
        lambda command, **kwargs: (
            commands.append(command) or subprocess.CompletedProcess(command, 0, "", "")
        ),
    )
    service_control.start_restart(tmp_path, Path(workspace.root))
    assert "--setenv=PYTHON_STORE_MANAGER=/opt/py-store" in commands[0]


def test_queue_refuses_privilege_block_without_creating_job(tmp_path, monkeypatch, identity):
    monkeypatch.setattr(
        service_control,
        "service_identity",
        lambda **kwargs: replace(identity, privilege_blocked=True),
    )
    monkeypatch.setattr(
        service_control.subprocess, "run", lambda *args, **kwargs: pytest.fail("started a worker")
    )
    with pytest.raises(RuntimeError, match="권한"):
        service_control.start_restart(tmp_path, Path(identity.root))
    assert not (tmp_path / "service-restarts").exists()


def test_restart_status_refuses_symlink_and_hides_internal_configuration(tmp_path, identity):
    job = "ef" * 16
    path = tmp_path / "service-restarts" / f"{job}.json"
    write_private_json(path, {"job": job, "state": "pending", "configuration": asdict(identity)})
    assert service_control.restart_status(tmp_path, job) == {"job": job, "state": "pending"}
    other = tmp_path / "other.json"
    path.rename(other)
    path.symlink_to(other)
    with pytest.raises(ValueError):
        service_control.restart_status(tmp_path, job)


def test_worker_launch_waits_until_response_background_and_records_failure(
    tmp_path, monkeypatch, identity
):
    tasks = []
    commands = []

    def fail(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 1, "", "private failure")

    monkeypatch.setattr(service_control.subprocess, "run", fail)
    job = service_control.start_restart(tmp_path, Path(identity.root), defer=tasks.append)
    assert commands == [] and len(tasks) == 1
    assert service_control.restart_status(tmp_path, job)["state"] == "pending"
    tasks[0]()
    assert len(commands) == 1
    result = service_control.restart_status(tmp_path, job)
    assert result["state"] == "failed" and "private" not in str(result)


@pytest.mark.parametrize("mode", ["runtime", "workspace"])
def test_worker_restarts_verified_runtime_or_workspace(tmp_path, monkeypatch, identity, mode):
    identity = replace(identity, mode=mode)
    monkeypatch.setattr(service_control, "service_identity", lambda **kwargs: identity)
    monkeypatch.setattr(service_restart_worker, "state_directory", lambda: tmp_path)
    monkeypatch.setattr(service_restart_worker, "_matches_worker", lambda value: value == identity)
    job = "ab" * 16
    path = tmp_path / "service-restarts" / f"{job}.json"
    write_private_json(path, {"job": job, "state": "pending", "configuration": asdict(identity)})
    called = []
    if mode == "workspace":
        monkeypatch.setattr(
            service_restart_worker, "restart_runtime", lambda value: pytest.fail("used runtime")
        )
        monkeypatch.setattr(
            service_restart_worker,
            "restart_workspace",
            lambda root, **kwargs: called.append(root) or "f" * 40,
        )
    else:
        monkeypatch.setattr(
            service_restart_worker,
            "restart_workspace",
            lambda root, **kwargs: pytest.fail("used workspace"),
        )
        monkeypatch.setattr(
            service_restart_worker, "restart_runtime", lambda value: called.append(value)
        )
    assert service_restart_worker.run(job) == 0
    assert len(called) == 1
    result = json.loads(path.read_text(encoding="utf-8"))
    assert result["state"] == "success" and result["checked_at"].endswith("+09:00")
    assert ("release" in result) == (mode == "workspace")
    assert service_restart_worker.run(job) == 1
    assert json.loads(path.read_text(encoding="utf-8"))["state"] == "success"
    assert len(called) == 1


def test_worker_refuses_changed_or_foreign_service(tmp_path, monkeypatch, identity):
    job = "ab" * 16
    path = tmp_path / "service-restarts" / f"{job}.json"
    write_private_json(
        path,
        {"job": job, "state": "pending", "configuration": asdict(replace(identity, root="/other"))},
    )
    monkeypatch.setattr(service_restart_worker, "state_directory", lambda: tmp_path)
    monkeypatch.setattr(
        service_restart_worker,
        "restart_runtime",
        lambda value: pytest.fail("restarted foreign service"),
    )
    assert service_restart_worker.run(job) == 1
    assert json.loads(path.read_text(encoding="utf-8"))["state"] == "failed"


def test_worker_failure_records_fixed_message(tmp_path, monkeypatch, identity):
    job = "cd" * 16
    path = tmp_path / "service-restarts" / f"{job}.json"
    write_private_json(path, {"job": job, "state": "pending", "configuration": asdict(identity)})
    monkeypatch.setattr(service_restart_worker, "state_directory", lambda: tmp_path)
    monkeypatch.setattr(service_restart_worker, "_matches_worker", lambda value: True)

    def fail(value):
        raise subprocess.CalledProcessError(1, ["private/path"], stderr="private details")

    monkeypatch.setattr(service_restart_worker, "restart_runtime", fail)
    assert service_restart_worker.run(job) == 1
    result = service_control.restart_status(tmp_path, job)
    assert result["state"] == "failed" and "private" not in str(result)


def test_worker_requires_own_python_view_and_source(monkeypatch, identity):
    monkeypatch.chdir(identity.root)
    monkeypatch.setattr(sys, "prefix", str(Path(identity.root) / ".venv"))
    monkeypatch.setattr(
        service_restart_worker,
        "__file__",
        str(
            Path(identity.root)
            / ".venv/lib/python3.12/site-packages/sshift/service_restart_worker.py"
        ),
    )
    assert service_restart_worker._matches_worker(identity)
    monkeypatch.setattr(sys, "prefix", "/foreign/.venv")
    assert not service_restart_worker._matches_worker(identity)


def test_runtime_restart_requires_new_service_pid_and_healthy_response(monkeypatch, identity):
    commands = []
    monkeypatch.setattr(
        service_control.subprocess,
        "run",
        lambda command, **kwargs: (
            commands.append(command) or subprocess.CompletedProcess(command, 0, "", "")
        ),
    )
    monkeypatch.setattr(
        service_restart_worker,
        "read_health",
        lambda authority, port: {"status": "ok", "service": "sshift"},
    )
    values = iter([identity, replace(identity, pid=124)])
    monkeypatch.setattr(service_control, "service_identity", lambda **kwargs: next(values))
    service_restart_worker.restart_runtime(identity)
    assert commands == [
        [service_control.SUDO, "-n", service_control.SYSTEMCTL, "restart", "sshift.service"]
    ]
    monkeypatch.setattr(service_control, "service_identity", lambda **kwargs: identity)
    with pytest.raises(RuntimeError, match="상태"):
        service_restart_worker.restart_runtime(identity, timeout=0.001, pause=0)


def test_runtime_restart_rechecks_configuration_before_command(monkeypatch, identity):
    monkeypatch.setattr(
        service_control, "service_identity", lambda **kwargs: replace(identity, pid=999)
    )
    monkeypatch.setattr(
        service_control.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("restarted replaced service"),
    )
    with pytest.raises(RuntimeError, match="변경"):
        service_restart_worker.restart_runtime(identity)


def test_hosted_health_reports_workspace_startup(monkeypatch, web, hosted) -> None:
    client, app, runner = hosted
    monkeypatch.setenv("SSHIFT_RUNTIME", "workspace")
    monkeypatch.setenv("SSHIFT_ENVIRONMENT", "dev")
    monkeypatch.setenv("SSHIFT_RELEASE", "cd" * 20)
    assert client.get("/api/health").json() == {
        "status": "ok",
        "service": "sshift",
        "environment": "dev",
        "runtime": "workspace",
        "release": "cd" * 20,
    }
    runner.assert_not_awaited()
    del app
    del web


def test_restart_route_uses_shared_worker(monkeypatch, web, hosted) -> None:
    client, app, runner = hosted
    calls: list[tuple[object, object]] = []

    def start(state_dir, repo, **kwargs) -> str:
        assert callable(kwargs["defer"])
        calls.append((state_dir, repo))
        return "12" * 16

    monkeypatch.setattr(service_control, "start_restart", start)
    monkeypatch.setattr(service_control, "workspace_root", lambda: web.settings.state_dir)
    token, admin = web.signup("admin@example.com")
    client.cookies.set(COOKIE, token, domain="sshift.example.com", path="/")
    response = client.post(
        "/api/service/restart",
        json={},
        headers={"Origin": ORIGIN, "X-SSHIFT-CSRF": admin.csrf},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "accepted": True, "job": "12" * 16}
    assert calls == [(web.settings.state_dir, web.settings.state_dir)]
    runner.assert_not_awaited()
    del app
