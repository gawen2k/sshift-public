"""Host metrics parsing and API boundaries. SSH is mocked except the local /proc script."""

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sftp_support import SessionFactory

from sshift.app import app, get_browser
from sshift.host_metrics import METRICS_SCRIPT, interpret_metrics, metrics_command, parse_metrics
from sshift.ssh_browser import BrowserService
from sshift.ssh_diagnostics import CommandResult, ConnectionRequest, DiagnosticError

ORIGIN = "http://127.0.0.1:8765"
CONNECTION = {"target": "oci-dev", "root": "/srv/metric-secret-root"}
LISTING = {"version": 1, "entries": [{"name_hex": b"folder".hex(), "kind": "directory", "size": 0, "mtime_ns": 0}]}


def sample(tag, cpu, cores, mem, load, uptime, nets, disks):
    lines = [
        f"cpu {tag} {' '.join(str(item) for item in cpu)}",
        f"cores {tag} {cores}",
        f"mem {tag} {' '.join(str(item) for item in mem)}",
        f"load {tag} {' '.join(load)}",
        f"uptime {tag} {uptime}",
    ]
    lines.extend(f"net {tag} {name} {rx} {tx}" for name, rx, tx in nets)
    lines.extend(f"disk {tag} {name} {read} {write}" for name, read, write in disks)
    return lines


def payload(second_net=(("eth0", 5000, 1500),), second_disk=(("vda", 300, 250),), uptime="11.0"):
    lines = [
        "SSHIFT_METRICS_V1",
        *sample("a", (1, 0, 1, 100, 0, 0, 0, 0), 2, (1000, 400, 100, 80),
                ("0.10", "0.20", "0.30"), "10.0", [("eth0", 1000, 500)], [("vda", 100, 50)]),
        *sample("b", (5, 0, 3, 180, 2, 0, 0, 0), 2, (1000, 250, 100, 40),
                ("0.50", "0.40", "0.30"), uptime, second_net, second_disk),
        "SSHIFT_METRICS_END",
    ]
    return ("\n".join(lines) + "\n").encode()


def test_rates_use_the_second_sample_and_ignore_the_folder():
    parsed = parse_metrics(payload())
    assert parsed["cpu"] == {"percent": 6.8, "iowait_percent": 2.2}
    assert parsed["cores"] == 2
    assert parsed["load"] == {"m1": 0.5, "m5": 0.4, "m15": 0.3}
    assert parsed["memory"]["used"] == 750 * 1024
    assert parsed["memory"]["swap_used"] == 60 * 1024
    assert parsed["interval_ms"] == 1000
    assert parsed["network"] == [{"name": "eth0", "rx_bps": 4000, "tx_bps": 1000}]
    assert parsed["disks"] == [{"name": "vda", "read_bps": 102400, "write_bps": 102400}]
    assert parsed["uptime_seconds"] == 11


def test_short_or_wrapped_intervals_keep_gauges_without_inventing_zero_rates():
    stalled = parse_metrics(payload(uptime="10.1"))
    assert stalled["interval_ms"] == 100
    assert stalled["cpu"]["percent"] == 6.8
    assert stalled["network"][0]["rx_bps"] is None
    wrapped = parse_metrics(payload(second_net=(("eth0", 10, 1500),)))
    assert wrapped["network"] == [{"name": "eth0", "rx_bps": None, "tx_bps": 1000}]
    appeared = parse_metrics(payload(second_net=(("eth0", 5000, 1500), ("wlan0", 8, 9))))
    assert appeared["network"][1] == {"name": "wlan0", "rx_bps": None, "tx_bps": None}


@pytest.mark.parametrize("stdout", [
    b"SSHIFT_METRICS_V1\ncpu a 1\nSSHIFT_METRICS_END\n",
    payload() + b"host secret.example\n",
    payload().replace(b"eth0", b"eth0;rm"),
    payload().replace(b"SSHIFT_METRICS_END\n", b""),
    "SSHIFT_METRICS_V1\ncpu a 1 0 0 1 0 0 0 0\n".encode() + b"\0",
])
def test_malformed_metrics_are_rejected_without_echoing_them(stdout):
    with pytest.raises(ValueError):
        parse_metrics(stdout)
    error_result = CommandResult(0, stdout, b"secret stderr")
    with pytest.raises(DiagnosticError) as error:
        interpret_metrics(error_result)
    assert error.value.code == "metrics_unavailable"
    assert "secret" not in error.value.message


def test_remote_command_is_fixed_and_omits_the_folder():
    command = metrics_command(ConnectionRequest("alias", CONNECTION["root"]))
    rendered = "\n".join(command)
    assert command[0] == "ssh"
    assert "sshift-metrics" in command[-1]
    assert "/proc/stat" in command[-1]
    assert CONNECTION["root"] not in rendered
    assert "rm " not in METRICS_SCRIPT


def test_metrics_screen_keeps_names_as_text():
    node = shutil.which("node")
    assert node
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, str(root / "tests/metrics_ui.cjs"), str(root / "src/sshift/static/metrics.js"),
         str(root / "src/sshift/static/web.html"), str(root / "src/sshift/static/index.html")],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_linux_proc_script_produces_a_bounded_snapshot():
    completed = subprocess.run(
        ["/bin/sh", "-c", METRICS_SCRIPT, "sshift-metrics"],
        capture_output=True, timeout=5, check=False,
    )
    if completed.returncode == 40:
        pytest.skip("/proc metrics are not available on this host")
    assert completed.returncode == 0, completed.stderr
    parsed = parse_metrics(completed.stdout)
    assert parsed["memory"]["total"] > 0
    assert parsed["cores"] >= 1
    assert parsed["interval_ms"] is None or 500 <= parsed["interval_ms"] <= 3000
    assert CONNECTION["root"] not in completed.stdout.decode()


@pytest.fixture
def metrics_client():
    session_runner = AsyncMock(return_value=CommandResult(
        0, b"SSHIFT_LIST_V1\0" + json.dumps(LISTING).encode() + b"\0", b""))
    metrics_runner = AsyncMock(return_value=CommandResult(0, payload(), b""))
    service = BrowserService(SessionFactory(session_runner), metrics_runner=lambda _connection: metrics_runner)
    app.dependency_overrides[get_browser] = lambda: service
    try:
        with TestClient(app, base_url=ORIGIN) as client:
            token = client.get("/api/ssh/token", headers={"X-SSHIFT-Request": "1"}).json()["token"]
            yield client, service, metrics_runner, {"Origin": ORIGIN, "X-SSHIFT-Token": token}
    finally:
        app.dependency_overrides.clear()


def test_metrics_api_uses_context_and_keeps_the_file_session(metrics_client):
    client, service, runner, headers = metrics_client
    opened = client.post("/api/files/open", json=CONNECTION, headers=headers)
    assert opened.status_code == 200
    context = opened.json()["context"]
    response = client.post("/api/host/metrics", json={"context": context}, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok" and body["context"] == context
    assert body["network"][0]["name"] == "eth0"
    assert CONNECTION["root"] not in response.text
    assert service._contexts[context].session.alive
    calls = runner.await_count
    rejected = client.post("/api/host/metrics", json={"context": context, "root": CONNECTION["root"]}, headers=headers)
    assert rejected.status_code == 400 and runner.await_count == calls
    runner.return_value = CommandResult(40, b"secret /proc", b"secret")
    failed = client.post("/api/host/metrics", json={"context": context}, headers=headers)
    assert failed.status_code == 422 and failed.json()["code"] == "metrics_unavailable"
    assert "secret" not in failed.text
    assert context in service._contexts and service._contexts[context].session.alive
    listed = client.post("/api/files/list", json={"context": context, "path": ""}, headers=headers)
    assert listed.status_code == 200


def test_metrics_api_requires_the_local_boundary_and_reports_busy(metrics_client):
    client, service, runner, headers = metrics_client
    assert client.get("/").text.find('id="metrics-dialog"') > 0
    assert client.post("/api/host/metrics", json={"context": "a" * 32}, headers={**headers, "Origin": "https://attacker.example"}).status_code == 403
    context = client.post("/api/files/open", json=CONNECTION, headers=headers).json()["context"]
    assert service._slot.acquire(blocking=False)
    try:
        busy = client.post("/api/host/metrics", json={"context": context}, headers=headers)
    finally:
        service._slot.release()
    assert busy.status_code == 409 and busy.json()["code"] == "busy"
    assert runner.await_count == 0
