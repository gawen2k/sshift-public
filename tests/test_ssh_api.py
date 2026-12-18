"""Exercise the local HTTP boundary with a fake diagnostic transport, never OCI."""

from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from sshift.app import app, get_diagnostics
from sshift.ssh_diagnostics import CommandResult, DiagnosticService

ORIGIN = "http://127.0.0.1:8765"
VALID_REQUEST = {"target": "oci-dev", "root": "/srv/project"}


@pytest.fixture
def local_client():
    runner = AsyncMock(return_value=CommandResult(0, b"SSHIFT_ROOT_V1\0/srv/project\0", b""))
    service = DiagnosticService(runner)
    app.dependency_overrides[get_diagnostics] = lambda: service
    try:
        with TestClient(app, base_url=ORIGIN) as client:
            yield client, runner
    finally:
        app.dependency_overrides.clear()


def request_headers(client):
    response = client.get("/api/ssh/token", headers={"X-SSHIFT-Request": "1"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return {"Origin": ORIGIN, "X-SSHIFT-Token": response.json()["token"]}


def test_form_assets_do_not_diagnose_until_explicit_submission(local_client):
    client, runner = local_client
    page = client.get("/")
    assert 'id="connection-form"' in page.text
    assert 'name="target"' in page.text and 'name="root"' in page.text
    assert 'type="password"' not in page.text
    assert 'aria-live="polite"' in page.text
    assert client.get("/static/connection.js").status_code == 200
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    request_headers(client)
    runner.assert_not_awaited()
    assert client.get("/api/ssh/diagnose").status_code == 405


def test_valid_request_checks_the_root_with_mocked_ssh(local_client):
    client, runner = local_client
    response = client.post("/api/ssh/diagnose", json=VALID_REQUEST, headers=request_headers(client))
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["root"] == "/srv/project"
    assert "target" not in response.json()
    assert response.headers["cache-control"] == "no-store"
    runner.assert_awaited_once()
    assert runner.call_args.args[0][-2] == "oci-dev"


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://attacker.example"},
        {"Origin": "null"},
        {"Origin": "http://127.0.0.1:9000"},
        {"Origin": "http://localhost:8765"},
        {"Origin": "http://127.0.0.1:8765.evil.example"},
        {"Host": "attacker.example:8765"},
        {"Host": "127.0.0.1.evil.example:8765"},
        {"Host": "localhost@attacker.example"},
        {"Host": "127.0.0.1:8765/path"},
        {"Host": "127.0.0.1:bad"},
        {"Sec-Fetch-Site": "cross-site"},
        {"X-SSHIFT-Token": "wrong"},
    ],
)
def test_foreign_origin_rebinding_or_wrong_token_never_reaches_ssh(local_client, headers):
    client, runner = local_client
    safe_headers = request_headers(client)
    safe_headers.update(headers)
    response = client.post("/api/ssh/diagnose", json=VALID_REQUEST, headers=safe_headers)
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"
    runner.assert_not_awaited()


@pytest.mark.parametrize("missing", ["Origin", "X-SSHIFT-Token"])
def test_missing_origin_or_token_is_rejected(local_client, missing):
    client, runner = local_client
    headers = request_headers(client)
    del headers[missing]
    assert client.post("/api/ssh/diagnose", json=VALID_REQUEST, headers=headers).status_code == 403
    runner.assert_not_awaited()


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-SSHIFT-Request": "1", "Origin": "https://attacker.example"},
        {"X-SSHIFT-Request": "1", "Host": "attacker.example"},
        {"X-SSHIFT-Request": "1", "Sec-Fetch-Site": "cross-site"},
    ],
)
def test_token_is_only_available_to_local_app_requests(local_client, headers):
    client, runner = local_client
    assert client.get("/api/ssh/token", headers=headers).status_code == 403
    runner.assert_not_awaited()


@pytest.mark.parametrize("origin", ["http://localhost:8765", "http://[::1]:8765"])
def test_other_loopback_origins_must_match_their_host(local_client, origin):
    _, runner = local_client
    with TestClient(app, base_url=origin) as client:
        headers = request_headers(client)
        headers["Origin"] = origin
        assert (
            client.post("/api/ssh/diagnose", json=VALID_REQUEST, headers=headers).status_code == 200
        )
    runner.assert_awaited_once()


@pytest.mark.parametrize(
    "data,expected",
    [
        ({}, "invalid_request"),
        ([], "invalid_request"),
        ({**VALID_REQUEST, "password": "secret"}, "invalid_request"),
        ({**VALID_REQUEST, "target": ["host"]}, "invalid_request"),
        ({**VALID_REQUEST, "target": "host;secret"}, "invalid_target"),
        ({**VALID_REQUEST, "root": "/secret/../other"}, "invalid_root"),
    ],
)
def test_invalid_payload_is_not_echoed_and_does_not_start_ssh(local_client, data, expected):
    client, runner = local_client
    response = client.post("/api/ssh/diagnose", json=data, headers=request_headers(client))
    assert response.status_code == 400
    assert response.json()["code"] == expected
    assert "secret" not in response.text
    runner.assert_not_awaited()


@pytest.mark.parametrize(
    "body,media,status",
    [
        (b'{"target":"secret","target":"another","root":"/srv/project"}', "application/json", 400),
        (b"not json secret", "application/json", 400),
        (b"\xffsecret", "application/json", 400),
        (b"[" * 3000, "application/json", 400),
        (b"secret" * 2000, "application/json", 413),
        (b"target=secret", "application/x-www-form-urlencoded", 400),
    ],
)
def test_malformed_deep_large_or_non_json_bodies_are_safe(local_client, body, media, status):
    client, runner = local_client
    headers = request_headers(client)
    headers["Content-Type"] = media
    response = client.post("/api/ssh/diagnose", content=body, headers=headers)
    assert response.status_code == status
    assert "secret" not in response.text
    runner.assert_not_awaited()


def test_raw_ssh_errors_do_not_reach_http_response(local_client):
    client, runner = local_client
    runner.return_value = CommandResult(
        255, b"secret stdout", b"secret-user@secret-host: Permission denied"
    )
    response = client.post("/api/ssh/diagnose", json=VALID_REQUEST, headers=request_headers(client))
    assert response.status_code == 502
    assert response.json()["code"] == "authentication"
    assert "secret" not in response.text
