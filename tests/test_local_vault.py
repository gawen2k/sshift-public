"""Per-server file interoperability and account-free local boundaries; mock SSH only."""

import asyncio
import base64
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sftp_support import SessionFactory

from sshift import app as local_app
from sshift.local_vault import LocalVault, decode_site, decrypt_file, is_vault_target
from sshift.ssh_browser import BrowserService
from sshift.ssh_diagnostics import CommandResult, ConnectionRequest

PASSWORD = "설정 파일 열기 암호 🔑"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def envelope(web):
    node = shutil.which("node")
    assert node
    result = subprocess.run(
        [node, str(ROOT / "tests/server_file_encrypt.cjs"),
         str(ROOT / "src/sshift/static/server-file.js")],
        input=json.dumps({"data": web.data, "password": PASSWORD}),
        capture_output=True, text=True, timeout=10, check=True,
    )
    return json.loads(result.stdout)


def test_browser_encrypts_python_opens_without_plaintext(envelope, web):
    assert decrypt_file(envelope, PASSWORD) == web.data
    serialized = json.dumps(envelope)
    assert web.data["host"] not in serialized
    assert web.data["private_key"] not in serialized
    assert PASSWORD not in serialized
    site = decode_site(envelope, PASSWORD)
    assert site.host == web.data["host"]
    assert site.root == web.data["root"]
    assert "PRIVATE KEY" in site.credential.decode()
    assert "private_key" not in site.public()


@pytest.mark.parametrize("change", ["password", "tag", "salt", "iv", "version", "iterations", "field", "size"])
def test_invalid_file_and_password_are_rejected(envelope, change):
    file = dict(envelope)
    password = PASSWORD
    if change == "password":
        password = "wrong-password"
    elif change in {"tag", "salt", "iv"}:
        field = "ciphertext" if change == "tag" else change
        data = bytearray(base64.b64decode(file[field]))
        data[0] ^= 1
        file[field] = base64.b64encode(data).decode()
    elif change == "version":
        file["version"] = True
    elif change == "iterations":
        file["iterations"] = 10**12
    elif change == "size":
        file["ciphertext"] = "A" * 100_001
    else:
        file["extra"] = "unexpected"
    with pytest.raises(ValueError):
        decrypt_file(file, password)


@pytest.fixture
def local(monkeypatch):
    browser = BrowserService(slot=local_app.ssh_slot)
    vault = LocalVault(browser)
    browser._session_factory = vault.connect
    monkeypatch.setattr(local_app, "vault", vault)
    monkeypatch.setattr(local_app, "browser", browser)
    runner = AsyncMock(return_value=CommandResult(0, b'SSHIFT_LIST_V1\0{"version":1,"entries":[]}\0', b""))
    factory = SessionFactory(runner)
    async def connect(site, connection):
        return await factory(connection)
    connector = AsyncMock(side_effect=connect)
    vault.connector.connect = connector
    with TestClient(local_app.app, base_url="http://127.0.0.1") as client:
        token = client.get("/api/ssh/token", headers={"X-SSHIFT-Request": "1"}).json()["token"]
        headers = {"Origin": "http://127.0.0.1", "X-SSHIFT-Token": token}
        yield client, headers, vault, connector, factory


def test_account_free_open_lock_and_mock_listing(local, envelope):
    client, headers, vault, connector, factory = local
    assert client.get("/vault").status_code == 200
    assert 'data-client-mode="local"' in client.get("/vault").text
    payload = {"file": envelope, "password": PASSWORD}
    assert client.post("/api/vault/unlock", json=payload).status_code == 403
    assert client.post("/api/vault/unlock", json=payload,
                       headers={**headers, "Origin": "https://evil.example"}).status_code == 403
    response = client.post("/api/vault/unlock", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    site = response.json()["site"]
    connector.assert_not_awaited()
    assert "credential" not in site and "private_key" not in site
    assert client.post("/api/vault/list", json={}, headers=headers).json()["sites"] == [site]
    response = client.post(f'/api/vault/sites/{site["id"]}/open', json={}, headers=headers)
    assert response.status_code == 200, response.text
    context = response.json()["context"]
    assert factory.sessions[0].alive
    assert client.post("/api/files/list", json={"context": context, "path": ""}, headers=headers).status_code == 200
    assert client.post("/api/vault/lock", json={"site": site["id"]}, headers=headers).status_code == 200
    assert not factory.sessions[0].alive
    assert not vault.sites
    assert client.post("/api/files/list", json={"context": context, "path": ""}, headers=headers).status_code == 410
    assert client.post(f'/api/vault/sites/{site["id"]}/open', json={}, headers=headers).status_code == 410


def test_hosted_has_no_anonymous_vault_api(web):
    from sshift.web_app import create_app
    with TestClient(create_app(web.settings, sender=web.mail), base_url=web.settings.origin) as client:
        response = client.post("/api/vault/unlock", json={}, headers={"Origin": web.settings.origin})
        assert response.status_code in {401, 404}


def test_lock_cancels_pending_initial_connection(local, envelope):
    _, _, vault, _, _ = local
    async def run():
        site = await vault.unlock(envelope, PASSWORD)
        started = asyncio.Event()
        async def waiting():
            started.set()
            await asyncio.Future()
        task = asyncio.create_task(waiting())
        vault.pending[task] = site.id
        await started.wait()
        vault.lock(site.id)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not vault.sites
    asyncio.run(run())


def test_private_network_policy_is_local_only(web):
    from sshift.web_sites import SiteConnector
    site = web.sites.save(web.signup("private@example.com")[1], web.data)
    async def resolve(host, port):
        return ["10.1.2.3"]
    async def run():
        hosted = SiteConnector(web.sites, resolver=resolve)
        with pytest.raises(Exception) as error:
            async with hosted.isolated(site, ["ssh", "target", "command"]):
                pass
        assert error.value.code == "host_not_allowed"
        local = SiteConnector(web.sites, resolver=resolve, local_network=True)
        async with local.isolated(site, ["ssh", "target", "command"]) as command:
            assert command[-2] == "ubuntu@10.1.2.3"
            assert "StrictHostKeyChecking=no" not in command
    asyncio.run(run())


def test_duplicate_file_fields_rejected(envelope):
    raw = json.dumps(envelope)
    raw = raw[:-1] + ',"version":1}'
    with pytest.raises(ValueError, match="형식"):
        decrypt_file(raw, PASSWORD)


def test_idle_expiry_preserves_active_file_and_lock_is_per_server(local, envelope):
    _, _, vault, _, factory = local
    now = [0.0]
    vault.clock = vault.browser._clock = lambda: now[0]
    async def run():
        idle = await vault.unlock(envelope, PASSWORD)
        active = await vault.unlock(envelope, PASSWORD)
        listing = await vault.browser.open(ConnectionRequest(active.id, active.root))
        now[0] = 590
        vault.browser.activity(listing["context"])
        now[0] = 601
        vault.prune()
        assert idle.id not in vault.sites
        assert active.id in vault.sites and factory.sessions[0].alive
        vault.lock(idle.id)
        assert factory.sessions[0].alive
        now[0] = 1191
        vault.prune()
        assert not vault.sites and not factory.sessions[0].alive
    asyncio.run(run())


def test_vault_prefix_does_not_capture_existing_ssh_aliases():
    assert not is_vault_target("vault-server")
    assert is_vault_target("vault-" + "a" * 32)


def test_direct_local_open_is_bound_to_unlocked_file(local, envelope):
    client, headers, vault, _, _ = local
    site = client.post("/api/vault/unlock", json={"file": envelope, "password": PASSWORD}, headers=headers).json()["site"]
    wrong = client.post("/api/files/open", json={"target": site["id"], "root": "/other"}, headers=headers)
    assert wrong.status_code == 400
    response = client.post("/api/files/open", json={"target": site["id"], "root": site["root"]}, headers=headers)
    assert response.status_code == 200, response.text
    vault.lock(site["id"])
    assert client.post("/api/files/open", json={"target": site["id"], "root": site["root"]}, headers=headers).status_code == 410
