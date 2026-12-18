"""HTTPS boundary, OTP/account/site APIs and tenant-isolated mock browsing."""

import json
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from cryptography.hazmat.primitives import serialization
from fastapi.testclient import TestClient
from sftp_support import SessionFactory

from sshift.ssh_browser import BrowserError
from sshift.ssh_diagnostics import CommandResult
from sshift.web_app import create_app
from sshift.web_auth import COOKIE

ORIGIN = "https://sshift.example.com"
ENTRY_NAVIGATION = {
    "Sec-Fetch-Site": "cross-site",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
}


@pytest.fixture
def hosted(web):
    app = create_app(web.settings, sender=web.mail, clock=lambda: web.now[0])
    runner = AsyncMock(
        return_value=CommandResult(0, b'SSHIFT_LIST_V1\0{"version":1,"entries":[]}\0', b"")
    )
    app.state.browser.connector.run = runner
    factory = SessionFactory(runner)

    async def connect(site, connection):
        return await factory(connection)

    app.state.browser.connector.connect = connect
    app.state.browser.test_sessions = factory.sessions
    with TestClient(app, base_url=ORIGIN) as client:
        yield client, app, runner


def login(web, client, email="user@example.com"):
    token, user = web.signup(email)
    client.cookies.set(COOKIE, token, domain="sshift.example.com", path="/")
    return user, {"Origin": ORIGIN, "X-SSHIFT-CSRF": user.csrf}


def test_activity_renews_both_ttls_and_preserves_owner_session_and_revision(web, hosted):
    client, app, runner = hosted
    owner, headers = login(web, client)
    site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
    key = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()["context"]
    browser = app.state.browser
    binding = browser.bindings[key]
    context = binding.service._contexts[key]
    original = min(binding.expires, context.expires)
    now = [original - 1]
    browser.clock = binding.service._clock = lambda: now[0]
    token = client.cookies.get(COOKIE)
    other, other_headers = login(web, client, "other@example.com")
    assert client.post("/api/files/activity", json={"context": key}, headers=other_headers).status_code == 410
    assert context.expires < now[0] + 600 and key in browser.bindings
    client.cookies.set(COOKIE, token, domain="sshift.example.com", path="/")
    assert client.post("/api/files/activity", json={"context": key}, headers={"Origin": ORIGIN}).status_code == 403
    assert client.post("/api/files/activity", json={"context": key, "extra": 1}, headers=headers).status_code == 400
    assert client.post("/api/files/activity", json={"context": key}, headers=headers).status_code == 200
    assert binding.expires == context.expires == now[0] + 600
    now[0] = original + 1
    assert client.post("/api/files/activity", json={"context": key}, headers=headers).status_code == 200
    assert client.post(f"/api/sites/{site['id']}", json={**web.data, "private_key": "", "name": "Changed"}, headers=headers).status_code == 200
    assert client.post("/api/files/activity", json={"context": key}, headers=headers).status_code == 410
    assert not context.session.alive
    runner.assert_awaited_once()


@pytest.mark.parametrize("limit", ["idle", "total", "cancel"])
@pytest.mark.parametrize("blocked_phase", ["start", "body"])
def test_complete_hosted_app_bounds_download_send_and_cleans_up(web, monkeypatch, limit, blocked_phase):
    import asyncio

    from sshift import management

    monkeypatch.setattr(management, "TRANSFER_IDLE_TIMEOUT", 0.02 if limit == "idle" else 1)
    monkeypatch.setattr(management, "TRANSFER_TIMEOUT", 0.02 if limit == "total" else 1)
    token, owner = web.signup("download@example.com")
    application = create_app(web.settings, sender=web.mail, clock=lambda: web.now[0])
    site = application.state.sites.save(owner, web.data)

    async def run():
        runner = AsyncMock(return_value=CommandResult(0, b'SSHIFT_LIST_V1\0{"version":1,"entries":[]}\0', b""))
        factory = SessionFactory(runner)
        browser = application.state.browser

        async def connect(site, connection):
            return await factory(connection)

        browser.connector.connect = connect
        key = (await browser.open(owner, site.id))["context"]
        service = browser.bindings[key].service
        remote = AsyncMock()
        remote.size = 4
        remote.read.side_effect = [b"data", b""]
        factory.sessions[0].open_download = AsyncMock(return_value=remote)
        payload = json.dumps({"context": key, "path": "file"}).encode()
        sent_request = False
        blocked = asyncio.Event()
        scope = {
            "type": "http", "asgi": {"spec_version": "2.4"}, "method": "POST",
            "scheme": "https", "server": ("sshift.example.com", 443), "client": ("127.0.0.1", 1234),
            "http_version": "1.1", "path": "/api/files/download", "raw_path": b"/api/files/download",
            "query_string": b"", "headers": [
                (b"host", b"sshift.example.com"), (b"origin", ORIGIN.encode()),
                (b"cookie", f"{COOKIE}={token}".encode()), (b"x-sshift-csrf", owner.csrf.encode()),
                (b"content-type", b"application/json"),
            ],
        }

        async def receive():
            nonlocal sent_request
            if not sent_request:
                sent_request = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await asyncio.Future()

        async def send(message):
            if message["type"] == "http.response.start":
                assert message["status"] == 200
                headers = dict(message["headers"])
                assert headers[b"cache-control"] == b"no-store"
                assert headers[b"strict-transport-security"] == b"max-age=31536000"
                assert b"frame-ancestors 'none'" in headers[b"content-security-policy"]
            if message["type"] == f"http.response.{blocked_phase}":
                blocked.set()
                await asyncio.Future()

        try:
            task = asyncio.create_task(application(scope, receive, send))
            await asyncio.wait_for(blocked.wait(), 0.5)
            if limit == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 0.5)
            else:
                with pytest.raises(RuntimeError, match="response already started") as error:
                    await asyncio.wait_for(task, 0.5)
                assert isinstance(error.value.__cause__, BrowserError)
                assert error.value.__cause__.code == "timeout"
            remote.aclose.assert_awaited_once()
            if blocked_phase == "start":
                remote.read.assert_not_awaited()
            assert not browser.slot.locked() and key not in service._contexts
            assert key not in browser.bindings
        finally:
            await browser.aclose()

    asyncio.run(run())


def test_hosted_headers_cover_static_json_and_boundary_errors(hosted):
    client, _, _ = hosted
    responses = [client.get("/static/web.js"), client.get("/api/health"),
                 client.get("/absent"), client.post("/api/files/download", json={},
                 headers={"Origin": "https://attacker.example"})]
    assert [response.status_code for response in responses] == [200, 200, 404, 403]
    for response in responses:
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["strict-transport-security"] == "max-age=31536000"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


def test_email_signup_cookie_account_and_logout(web, hosted):
    client, app, runner = hosted
    response = client.post(
        "/api/auth/request",
        json={"email": "user@example.com", "purpose": "signup"},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 200 and len(web.sent) == 1
    assert web.sent[-1][1] not in response.text
    response = client.post(
        "/api/auth/verify",
        json={"email": "user@example.com", "purpose": "signup", "code": web.sent[-1][1]},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert (
        "Secure" in cookie
        and "HttpOnly" in cookie
        and "SameSite=lax" in cookie
        and "Domain=" not in cookie
    )
    account = client.get("/api/account").json()["account"]
    headers = {"Origin": ORIGIN, "X-SSHIFT-CSRF": account["csrf"]}
    assert (
        client.post("/api/account", json={"display_name": "내 계정"}, headers=headers).status_code
        == 200
    )
    assert client.get("/api/account").json()["account"]["display_name"] == "내 계정"
    assert (
        client.post("/api/auth/logout", json={"all_sessions": False}, headers=headers).status_code
        == 200
    )
    assert client.get("/api/account").status_code == 401
    runner.assert_not_awaited()


@pytest.mark.parametrize(
    "unsafe",
    [
        {"Host": "attacker.example"},
        {"Origin": "https://attacker.example"},
        {"Sec-Fetch-Site": "cross-site"},
    ],
)
def test_host_and_origin_protect_anonymous_auth(web, hosted, unsafe):
    client, app, runner = hosted
    response = client.post(
        "/api/auth/request",
        json={"email": "user@example.com", "purpose": "signup"},
        headers={"Origin": ORIGIN, **unsafe},
    )
    assert response.status_code == 403 and web.sent == []
    runner.assert_not_awaited()


def test_origin_required_duplicate_host_and_headers(hosted):
    client, app, runner = hosted
    assert client.post("/api/auth/request", json={}).status_code == 403
    assert (
        client.get(
            "/", headers=[("Host", "sshift.example.com"), ("Host", "attacker.example")]
        ).status_code
        == 403
    )
    page = client.get("/")
    assert page.status_code == 200 and 'id="auth-panel"' in page.text
    assert page.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert client.get("/static/web.js").status_code == 200
    assert client.get("/static/web.css").status_code == 200
    assert client.get("/static/../web_store.py").status_code == 404
    assert client.get("/api/health").json() == {"status": "ok", "service": "sshift"}
    runner.assert_not_awaited()


@pytest.mark.parametrize("site", ["same-site", "cross-site"])
@pytest.mark.parametrize("origin", [None, ORIGIN])
@pytest.mark.parametrize("user_gesture", [False, True])
def test_external_entry_navigation_opens_public_page(hosted, site, origin, user_gesture):
    client, _, runner = hosted
    headers = {**ENTRY_NAVIGATION, "Sec-Fetch-Site": site}
    if origin is not None:
        headers["Origin"] = origin
    if user_gesture:
        headers["Sec-Fetch-User"] = "?1"
    response = client.get("/", headers=headers)
    assert response.status_code == 200 and 'id="auth-panel"' in response.text
    assert response.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert client.get("/api/account").status_code == 401
    runner.assert_not_awaited()


@pytest.mark.parametrize(
    "unsafe",
    [
        {"Sec-Fetch-Mode": "cors"},
        {"Sec-Fetch-Mode": "no-cors"},
        {"Sec-Fetch-Mode": ""},
        {"Sec-Fetch-Dest": "iframe"},
        {"Sec-Fetch-Dest": "empty"},
        {"Sec-Fetch-Dest": ""},
        {"Sec-Fetch-Site": "invalid"},
        {"Host": "attacker.example"},
        {"Origin": "https://attacker.example"},
        {"Origin": "null"},
    ],
)
def test_entry_navigation_keeps_request_boundary(hosted, unsafe):
    client, _, runner = hosted
    response = client.get("/", headers={**ENTRY_NAVIGATION, **unsafe})
    assert response.status_code == 403 and response.json()["code"] == "forbidden"
    runner.assert_not_awaited()


@pytest.mark.parametrize(
    "duplicate",
    [
        ("Host", "attacker.example"),
        ("Origin", ORIGIN),
        ("Sec-Fetch-Site", "same-origin"),
        ("Sec-Fetch-Mode", "navigate"),
        ("Sec-Fetch-Dest", "document"),
    ],
)
def test_entry_navigation_rejects_duplicate_boundary_headers(hosted, duplicate):
    client, _, runner = hosted
    headers = [("Host", "sshift.example.com"), ("Origin", ORIGIN),
               *ENTRY_NAVIGATION.items(), duplicate]
    assert client.get("/", headers=headers).status_code == 403
    runner.assert_not_awaited()


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/"),
        ("POST", "/api/auth/request"),
        ("POST", "/api/account"),
        ("POST", "/api/auth/logout"),
        ("POST", "/api/files/upload"),
        ("POST", "/api/files/download"),
        ("GET", "/api/account"),
        ("GET", "/api/sites"),
        ("GET", "/api/health"),
        ("GET", "/static/web.html"),
        ("GET", "/static/web.js"),
        ("GET", "/static/site.webmanifest"),
    ],
)
def test_entry_navigation_does_not_authorize_api_or_assets(web, hosted, method, path):
    client, _, runner = hosted
    _, headers = login(web, client)
    response = client.request(method, path, headers={**headers, **ENTRY_NAVIGATION}, json={})
    assert response.status_code == 403 and response.json()["code"] == "forbidden"
    assert client.get("/api/account").status_code == 200
    assert len(web.sent) == 1  # The fixture signup only; no auth request was accepted.
    runner.assert_not_awaited()


def test_csrf_body_limit_duplicate_fields_and_admin_denial(web, hosted):
    client, app, runner = hosted
    user, headers = login(web, client)
    assert client.post("/api/sites", json=web.data, headers={"Origin": ORIGIN}).status_code == 403
    assert (
        client.post(
            "/api/sites", json=web.data, headers=[*headers.items(), ("X-SSHIFT-CSRF", "other")]
        ).status_code
        == 403
    )
    assert client.get("/api/admin/users").status_code == 403
    for raw, status in [
        (b"secret" * 12000, 413),
        (b'{"display_name":"secret","display_name":"other"}', 400),
        (b"[" * 3000, 400),
    ]:
        response = client.post(
            "/api/account", content=raw, headers={**headers, "Content-Type": "application/json"}
        )
        assert response.status_code == status and "secret" not in response.text
    runner.assert_not_awaited()


def test_anonymous_cannot_access_sites_or_raw_ssh(hosted):
    client, app, runner = hosted
    assert client.get("/api/sites").status_code == 401
    assert (
        client.post("/api/sites/unknown/open", json={}, headers={"Origin": ORIGIN}).status_code
        == 401
    )
    assert client.post("/api/ssh/diagnose", json={}, headers={"Origin": ORIGIN}).status_code == 404
    assert client.post("/api/files/open", json={}, headers={"Origin": ORIGIN}).status_code == 404
    runner.assert_not_awaited()


def test_site_crud_and_context_cross_account_and_revision(web, hosted):
    client, app, runner = hosted
    owner, headers = login(web, client)
    response = client.post("/api/sites", json=web.data, headers=headers)
    assert response.status_code == 200
    assert "PRIVATE KEY" not in response.text and "private_key" not in response.json()["site"]
    site = response.json()["site"]
    opened = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers)
    assert opened.status_code == 200
    context = opened.json()["context"]
    assert (
        client.post(
            "/api/files/list", json={"context": context, "path": "../secret"}, headers=headers
        ).status_code
        == 400
    )
    folders = client.post(
        "/api/files/list", json={"context": context, "path": "", "directories": True},
        headers=headers,
    )
    assert folders.status_code == 200
    assert all(entry["kind"] == "directory" for entry in folders.json()["entries"])
    assert (
        client.post(
            "/api/files/list", json={"context": context, "path": "", "directories": False},
            headers=headers,
        ).status_code
        == 400
    )
    other, other_headers = login(web, client, "other@example.com")
    assert client.get("/api/sites").json()["sites"] == []
    assert (
        client.post(f"/api/sites/{site['id']}", json=web.data, headers=other_headers).status_code
        == 404
    )
    assert (
        client.post(f"/api/sites/{site['id']}/open", json={}, headers=other_headers).status_code
        == 404
    )
    assert (
        client.post(
            "/api/files/list", json={"context": context, "path": ""}, headers=other_headers
        ).status_code
        == 410
    )
    assert (
        client.post(
            "/api/files/close", json={"context": context}, headers=other_headers
        ).status_code
        == 410
    )
    # Open plus the owner's folder-only listing; rejected requests never reach SSH.
    assert runner.await_count == 2
    # Return to the existing owner session without a new code or real SSH.
    with web.store.connect() as db:
        assert (
            db.execute("SELECT owner_id FROM sites WHERE id=?", (site["id"],)).fetchone()[0]
            == owner.id
        )
    user = app.state.auth.current(
        next(token for token in [c.value for c in client.cookies.jar] if token)
    )
    assert user.id == other.id


def test_site_edit_invalidates_context_and_archive(web, hosted):
    client, app, runner = hosted
    _, headers = login(web, client)
    site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
    context = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()[
        "context"
    ]
    response = client.post(
        f"/api/sites/{site['id']}", json={**web.data, "private_key": ""}, headers=headers
    )
    assert response.status_code == 200
    assert (
        client.post(
            "/api/files/list", json={"context": context, "path": ""}, headers=headers
        ).status_code
        == 410
    )
    assert (
        client.post(f"/api/sites/{site['id']}/archive", json={}, headers=headers).status_code == 200
    )
    assert client.get("/api/sites").json()["sites"] == []
    assert runner.await_count == 1


def test_admin_cannot_use_or_manage_another_accounts_connection(web, hosted):
    client, app, runner = hosted
    _, headers = login(web, client, "owner@example.com")
    site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
    _, admin_headers = login(web, client, "admin@example.com")
    assert client.get("/api/account").json()["account"]["role"] == "admin"
    assert client.get("/api/sites").json()["sites"] == []
    for action in ("diagnose", "open", "archive"):
        assert client.post(
            f"/api/sites/{site['id']}/{action}", json={}, headers=admin_headers
        ).status_code == 404
    assert client.post(
        f"/api/sites/{site['id']}", json=web.data, headers=admin_headers
    ).status_code == 404
    runner.assert_not_awaited()


def test_disabling_account_revokes_existing_cookie(web, hosted):
    client, app, runner = hosted
    user, headers = login(web, client)
    _, admin = web.signup("admin@example.com")
    web.auth.update_user(admin, user.id, "disabled", "member")
    assert client.get("/api/account").status_code == 401
    assert client.post("/api/sites", json=web.data, headers=headers).status_code == 401
    runner.assert_not_awaited()


def test_admin_account_management_and_last_admin(web, hosted):
    client, app, runner = hosted
    admin, headers = login(web, client, "admin@example.com")
    _, user = web.signup("member@example.com")
    assert len(client.get("/api/admin/users").json()["users"]) == 2
    assert (
        client.post(
            f"/api/admin/users/{user.id}",
            json={"status": "disabled", "role": "member"},
            headers=headers,
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/admin/users/{admin.id}",
            json={"status": "disabled", "role": "member"},
            headers=headers,
        ).status_code
        == 409
    )


def test_cli_hosted_mode_stays_loopback_and_one_worker():
    from sshift.__main__ import main

    with (
        patch("sys.argv", ["sshift", "--mode", "hosted", "--port", "8766"]),
        patch("sshift.__main__.uvicorn.run") as run,
    ):
        main()
    run.assert_called_once_with(
        "sshift.web_app:hosted_app",
        factory=True,
        host="127.0.0.1",
        port=8766,
        proxy_headers=False,
        workers=1,
    )


def test_invalid_crypto_configuration_creates_no_state(web, tmp_path):
    directory = tmp_path / "invalid-config-state"
    with pytest.raises(ValueError):
        create_app(
            replace(web.settings, state_dir=directory, credential_key="invalid"), sender=web.mail
        )
    assert not directory.exists()


def test_encrypted_openssh_api_stores_only_bound_ciphertext(web, hosted):
    client, app, runner = hosted
    user, headers = login(web, client)
    passphrase = "test-only-private-key-passphrase"
    encrypted = web.private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.BestAvailableEncryption(passphrase.encode()),
    ).decode()
    response = client.post(
        "/api/sites",
        json={**web.data, "private_key": encrypted, "passphrase": passphrase},
        headers=headers,
    )
    assert response.status_code == 200
    assert passphrase not in response.text and "PRIVATE KEY" not in response.text
    stored = app.state.sites.get(user, response.json()["site"]["id"])
    restored = serialization.load_ssh_private_key(app.state.sites.decrypt(stored), None)
    assert restored.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    ) == web.private.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    assert passphrase.encode() not in web.store.path.read_bytes()
    assert encrypted.encode() not in web.store.path.read_bytes()
    rejected = client.post(
        "/api/sites",
        json={**web.data, "private_key": encrypted, "passphrase": "wrong-secret"},
        headers=headers,
    )
    assert rejected.status_code == 400 and "wrong-secret" not in rejected.text
    runner.assert_not_awaited()


def test_hosted_metrics_stay_on_the_isolated_runner(web, hosted):
    import asyncio

    from test_host_metrics import payload

    from sshift.ssh_diagnostics import DiagnosticError

    client, app, runner = hosted
    _owner, headers = login(web, client)
    site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
    context = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()["context"]
    binding = app.state.browser.bindings[context]
    blocked = binding.service._metrics_runner(binding.service._contexts[context].connection)
    with pytest.raises(DiagnosticError):
        asyncio.run(blocked(["ssh"]))
    runner.return_value = CommandResult(0, payload(), b"")
    result = client.post("/api/host/metrics", json={"context": context}, headers=headers)
    assert result.status_code == 200 and result.json()["cpu"]["percent"] == 6.8
    # The fixture replaces connector.run, so the mock sees (site, ssh argv).
    command = "\n".join(runner.await_args.args[1])
    assert web.data["root"] not in command and "/proc/meminfo" in command
    assert binding.service._contexts[context].session.alive
    calls = runner.await_count
    _other, other_headers = login(web, client, "metrics-other@example.com")
    denied = client.post("/api/host/metrics", json={"context": context}, headers=other_headers)
    assert denied.status_code == 410 and runner.await_count == calls


def test_storage_is_bound_to_owner_revision_and_session(web, hosted):
    client, app, runner = hosted
    owner, headers = login(web, client)
    site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
    context = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()["context"]
    runner.return_value = CommandResult(0, b'SSHIFT_STORAGE_V1\0{"version":1,"partial":false,"storages":[{"path_hex":"","filesystem":"ext4","status":"ok","total":1000,"used":600,"available":350}]}\0', b"")
    result = client.post("/api/files/storage", json={"context": context}, headers=headers)
    assert result.status_code == 200 and result.json()["storages"][0]["used"] == 600
    assert result.headers["cache-control"] == "no-store"
    calls = runner.await_count
    assert client.post("/api/files/storage", json={"context": context}, headers={"Origin": ORIGIN}).status_code == 403
    assert client.post("/api/files/storage", json={"context": context, "root": "/other"}, headers=headers).status_code == 400
    other, other_headers = login(web, client, "other@example.com")
    assert client.post("/api/files/storage", json={"context": context}, headers=other_headers).status_code == 410
    assert runner.await_count == calls
    # Updating the owning site invalidates capacity access as well as file access.
    app.state.sites.save(owner, {**web.data, "name": "updated", "private_key": ""}, site["id"])
    with pytest.raises(BrowserError) as error:
        app.state.browser.binding(owner, context)
    assert error.value.code == "context_expired"


@pytest.mark.parametrize("change,status", [("archive", 410), ("logout", 401)])
def test_storage_rechecks_site_and_session_after_remote_response(web, hosted, change, status):
    client, app, runner = hosted
    owner, headers = login(web, client)
    site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
    context = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()["context"]

    async def changed_site(*args):
        if change == "archive":
            app.state.sites.retire(owner, site["id"])
        else:
            app.state.auth.logout(owner)
        return CommandResult(0, b'SSHIFT_STORAGE_V1\0{"version":1,"partial":false,"storages":[{"path_hex":"","filesystem":"ext4","status":"ok","total":1000,"used":600,"available":350}]}\0', b"")

    runner.side_effect = changed_site
    result = client.post("/api/files/storage", json={"context": context}, headers=headers)
    assert result.status_code == status and "storages" not in result.json()


@pytest.mark.parametrize("endpoint", ["delete", "move", "rename"])
@pytest.mark.parametrize("email", ["user@example.com", "admin@example.com"])
def test_hosted_mutations_authenticate_parse_and_block_ungranted_folders(web, hosted, endpoint, email):
    client, app, runner = hosted
    _, headers = login(web, client, email)
    site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
    context = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()["context"]
    session = app.state.browser.test_sessions[-1]
    session.management_kind = AsyncMock(return_value="file")
    session.move, session.remove = AsyncMock(), AsyncMock()
    response = client.post(f"/api/files/{endpoint}", content=b"not json", headers=headers)
    assert response.status_code == 400
    fields = {
        "delete": {"recursive": False, "confirmed": True},
        "move": {"destination": "renamed"},
        "rename": {"name": "renamed"},
    }
    response = client.post(f"/api/files/{endpoint}", json={
        "context": context, "path": "file", **fields[endpoint],
    }, headers=headers)
    assert response.status_code == 403 and response.json()["code"] == "management_blocked"
    response = client.post(f"/api/files/{endpoint}", content=b"not json", headers={"Origin": ORIGIN})
    assert response.status_code == 403 and response.json()["code"] == "forbidden"
    session.management_kind.assert_not_awaited()
    session.move.assert_not_awaited()
    session.remove.assert_not_awaited()
    runner.assert_awaited_once()


def test_allowed_hosted_creation_and_upload_remain_owner_bound_and_never_overwrite(web, hosted):
    from sshift.sftp import SftpError

    client, application, _ = hosted
    owner, headers = login(web, client)
    site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
    context = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()["context"]
    session = application.state.browser.test_sessions[-1]
    session.mkdir = AsyncMock()
    written = []

    async def upload(root, path, chunks, *, before_publish):
        assert root == web.data["root"] and path == "folder/한글.txt"
        if written:
            raise SftpError("target_exists")
        data = b"".join([chunk async for chunk in chunks])
        before_publish()
        written.append(data)
        return {"path": path, "size": len(data)}

    session.upload = AsyncMock(side_effect=upload)
    folder = {"context": context, "path": "", "name": "folder"}
    assert client.post("/api/files/mkdir", json=folder, headers=headers).status_code == 200
    session.mkdir.assert_awaited_once_with(web.data["root"], "folder")
    metadata = {"context": context, "path": "folder", "name": "한글.txt", "size": 4}
    binary_headers = {**headers, "Content-Type": "application/octet-stream",
                      "X-SSHIFT-Metadata": json.dumps(metadata)}
    response = client.post("/api/files/upload", content=b"data", headers=binary_headers)
    assert response.status_code == 200 and response.json()["path"] == "folder/한글.txt"
    response = client.post("/api/files/upload", content=b"evil", headers=binary_headers)
    assert response.status_code == 409 and response.json()["code"] == "target_exists"
    assert written == [b"data"] and context in application.state.browser.bindings
    # CSRF and tenant ownership still apply to the now-enabled operations.
    assert client.post("/api/files/mkdir", json=folder, headers={"Origin": ORIGIN}).status_code == 403
    assert client.post("/api/files/upload", content=b"data", headers={**binary_headers, "X-SSHIFT-CSRF": "wrong"}).status_code == 403
    _, other_headers = login(web, client, "other@example.com")
    assert client.post("/api/files/mkdir", json=folder, headers=other_headers).status_code == 410
    assert client.post("/api/files/upload", content=b"data", headers={
        **binary_headers, **other_headers,
    }).status_code == 410
    assert session.mkdir.await_count == 1 and session.upload.await_count == 2
    assert not application.state.browser.slot.locked()


@pytest.mark.parametrize("change,status", [("logout", 401), ("revision", 410)])
def test_hosted_upload_rechecks_authorization_before_publish(web, hosted, change, status):
    client, application, _ = hosted
    owner, headers = login(web, client)
    site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
    context = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()["context"]
    browser = application.state.browser
    session = browser.test_sessions[-1]
    published = []

    async def upload(root, path, chunks, *, before_publish):
        data = b"".join([chunk async for chunk in chunks])
        if change == "logout":
            application.state.auth.logout(owner)
        else:
            application.state.sites.save(owner, {**web.data, "name": "changed", "private_key": ""}, site["id"])
        before_publish()
        published.append(data)
        return {"path": path, "size": len(data)}

    session.upload = upload
    response = client.post("/api/files/upload", content=b"data", headers={
        **headers, "Content-Type": "application/octet-stream", "X-SSHIFT-Metadata": json.dumps({
            "context": context, "path": "", "name": "file", "size": 4,
        }),
    })
    assert response.status_code == status and not published
    assert context not in browser.bindings and not browser.slot.locked()


@pytest.mark.parametrize("operation", ["mkdir", "upload"])
@pytest.mark.parametrize("closed", [False, True])
def test_hosted_creation_failure_reclaims_only_closed_binding(web, hosted, operation, closed):
    from sshift.sftp import SftpError

    client, application, runner = hosted
    _, headers = login(web, client)
    site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
    context = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()["context"]
    browser = application.state.browser
    session = browser.test_sessions[-1]

    async def failed(root, path, *args, **kwargs):
        if closed:
            session.close()
        raise SftpError("operation_failed")

    setattr(session, operation, failed)
    data = {"context": context, "path": "", "name": "new"}
    if operation == "upload":
        response = client.post("/api/files/upload", content=b"data", headers={
            **headers, "Content-Type": "application/octet-stream",
            "X-SSHIFT-Metadata": json.dumps({**data, "size": 4}),
        })
    else:
        response = client.post("/api/files/mkdir", json=data, headers=headers)
    assert response.status_code == (410 if closed else 422)
    assert response.json()["code"] == ("connection_lost" if closed else "operation_failed")
    assert (context in browser.bindings) is not closed
    listing = client.post("/api/files/list", json={"context": context, "path": ""}, headers=headers)
    assert listing.status_code == (410 if closed else 200)
    assert runner.await_count == (1 if closed else 2)
    assert not browser.slot.locked()


def test_hosted_download_keeps_post_csrf_and_tenant_context(web, hosted):
    client, app, runner = hosted
    owner, headers = login(web, client)
    site = client.post("/api/sites", json=web.data, headers=headers).json()["site"]
    context = client.post(f"/api/sites/{site['id']}/open", json={}, headers=headers).json()["context"]
    session = app.state.browser.test_sessions[-1]
    remote = AsyncMock()
    remote.size = 4
    remote.read.side_effect = [b"data", b""]
    session.open_download = AsyncMock(return_value=remote)
    data = {"context": context, "path": "file.txt"}
    response = client.post("/api/files/download", json=data, headers={"Origin": ORIGIN})
    assert response.status_code == 403
    session.open_download.assert_not_awaited()
    assert client.get("/api/files/download", params=data).status_code == 405
    response = client.post("/api/files/download", json=data, headers=headers)
    assert response.status_code == 200 and response.content == b"data"
    assert response.headers["cache-control"] == "no-store" and "attachment" in response.headers["content-disposition"]
    remote.aclose.assert_awaited_once()
    _, other_headers = login(web, client, "other@example.com")
    response = client.post("/api/files/download", json=data, headers=other_headers)
    assert response.status_code == 410 and session.open_download.await_count == 1
    assert runner.await_count == 1
