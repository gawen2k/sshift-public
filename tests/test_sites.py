"""Credential ciphertext/ownership and pinned SSH invocation; no real SSH/DNS."""

import asyncio
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from sftp_support import SessionFactory

from sshift.ssh_browser import BrowseRequest, BrowserError, OperationRequest
from sshift.ssh_diagnostics import CommandResult, ConnectionRequest, DiagnosticError, ssh_command
from sshift.web_auth import WebError
from sshift.web_sites import HostedBrowser, SiteConnector, SiteService, host_key, private_key


def test_cancelled_allowed_upload_reclaims_context_and_hosted_binding(web):
    _, owner = web.signup("upload@example.com")
    site = web.sites.save(owner, web.data)

    async def run():
        runner = AsyncMock(return_value=CommandResult(0, b'SSHIFT_LIST_V1\0{"version":1,"entries":[]}\0', b""))
        factory = SessionFactory(runner)
        connector = AsyncMock()

        async def connect(site, connection):
            return await factory(connection)

        connector.connect = connect
        browser = HostedBrowser(web.sites, connector)
        key = (await browser.open(owner, site.id))["context"]
        service = browser.bindings[key].service
        session = factory.sessions[0]
        pending = asyncio.Event()

        async def upload(root, path, chunks, *, before_publish):
            try:
                pending.set()
                await asyncio.Future()
            finally:
                # The SFTP layer aborts the channel when a WRITE is interrupted.
                session.close()

        session.upload = upload

        async def chunks():
            yield b"data"

        request = OperationRequest.parse("upload", {"context": key, "path": "", "name": "file", "size": 4})
        task = asyncio.create_task(browser.operate(owner, request, chunks()))
        await pending.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not browser.slot.locked() and key not in service._contexts
        assert key not in browser.bindings and not session.alive
        await browser.aclose()

    asyncio.run(run())


def test_owned_sites_encrypted_keys_and_metadata_only(web):
    _, owner = web.signup("owner@example.com")
    _, other = web.signup("other@example.com")
    site = web.sites.save(owner, web.data)
    assert web.data["private_key"].encode() not in web.store.path.read_bytes()
    assert b"PRIVATE KEY" not in site.credential
    restored = serialization.load_ssh_private_key(web.sites.decrypt(site), None)
    assert restored.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    ) == web.private.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    assert "credential" not in site.public() and "private_key" not in site.public()
    assert web.sites.list(other) == []
    for operation in [
        lambda: web.sites.get(other, site.id),
        lambda: web.sites.save(other, web.data, site.id),
        lambda: web.sites.retire(other, site.id),
    ]:
        with pytest.raises(WebError) as error:
            operation()
        assert error.value.status == 404
    with pytest.raises(WebError):
        web.sites.decrypt(replace(site, id="another", owner=other.id))


def test_key_retain_rotation_and_archive_preserve_record(web):
    _, owner = web.signup("owner@example.com")
    site = web.sites.save(owner, web.data)
    updated = web.sites.save(owner, {**web.data, "name": "바뀐 이름", "private_key": ""}, site.id)
    assert updated.credential == site.credential and updated.revision == 2
    rotated = web.sites.save(owner, web.data, site.id)
    assert rotated.credential != updated.credential and rotated.revision == 3
    web.sites.retire(owner, site.id)
    assert web.sites.list(owner) == []
    with web.store.connect() as db:
        assert (
            db.execute("SELECT credential,enabled FROM sites WHERE id=?", (site.id,)).fetchone()[1]
            == 0
        )


@pytest.mark.parametrize(
    "key_format", [serialization.PrivateFormat.PKCS8, serialization.PrivateFormat.OpenSSH]
)
def test_encrypted_private_key_passphrase_and_invalid_keys(web, key_format):
    encrypted = web.private.private_bytes(
        serialization.Encoding.PEM,
        key_format,
        serialization.BestAvailableEncryption(b"test-passphrase"),
    ).decode()
    restored = serialization.load_ssh_private_key(
        private_key(encrypted, "test-passphrase").encode(), None
    )
    assert restored.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    ) == web.private.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    for value, password in [
        (encrypted, "wrong"),
        ("secret-invalid", ""),
        (web.data["host_key"], ""),
    ]:
        with pytest.raises(ValueError) as error:
            private_key(value, password)
        assert "secret-invalid" not in str(error.value) and "wrong" not in str(error.value)
    with pytest.raises(ValueError):
        host_key("ssh-ed25519 not-base64")


@pytest.mark.parametrize(
    "field,value",
    [
        ("host", "-oProxyCommand=bad"),
        ("host", "x;touch /tmp/no"),
        ("username", "root@other"),
        ("port", True),
        ("root", "/srv/../secret"),
        ("name", "x\nsecret"),
    ],
)
def test_site_rejects_option_and_path_injection(web, field, value):
    _, owner = web.signup("owner@example.com")
    with pytest.raises((ValueError, DiagnosticError)):
        web.sites.save(owner, {**web.data, field: value})


def test_ssh_key_memfd_cleanup_pinned_ip_and_strict_host_key(web):
    _, owner = web.signup("owner@example.com")
    site = web.sites.save(owner, web.data)
    observed = []

    async def run(command):
        observed.append(command)
        path = Path(command[command.index("-i") + 1])
        assert path.read_bytes() == web.sites.decrypt(site)
        assert path.stat().st_mode & 0o777 == 0o600
        known = next(
            value.split("=", 1)[1] for value in command if value.startswith("UserKnownHostsFile=")
        )
        assert Path(known).read_text() == f"sshift-{site.id} {site.host_key}\n"
        assert command[-2] == "ubuntu@8.8.8.8"
        assert command[1:3] == ["-F", "/dev/null"]
        for option in (
            "StrictHostKeyChecking=yes",
            "IdentityAgent=none",
            "IdentitiesOnly=yes",
            "ProxyCommand=none",
            "PasswordAuthentication=no",
            "GlobalKnownHostsFile=/dev/null",
        ):
            assert option in command
        return CommandResult(0, b"ok", b"")

    resolver = AsyncMock(return_value=["8.8.8.8"])
    connector = SiteConnector(web.sites, resolver, run)
    asyncio.run(connector.run(site, ssh_command(ConnectionRequest(site.id, site.root))))
    resolver.assert_awaited_once_with(site.host, 22)
    key_path = observed[0][observed[0].index("-i") + 1]
    assert not os.path.exists(key_path)
    assert "PRIVATE KEY" not in " ".join(observed[0])


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["::1"],
        ["::ffff:169.254.169.254"],
        ["10.0.0.1"],
        ["0.0.0.0"],
        ["224.0.0.1"],
        ["8.8.8.8", "127.0.0.1"],
    ],
)
def test_network_denials_and_dns_mixed_answers(web, addresses):
    _, owner = web.signup("owner@example.com")
    site = web.sites.save(owner, web.data)
    runner = AsyncMock()
    connector = SiteConnector(web.sites, AsyncMock(return_value=addresses), runner)
    with pytest.raises(WebError) as error:
        asyncio.run(connector.run(site, ssh_command(ConnectionRequest(site.id, site.root))))
    assert error.value.status == 403
    runner.assert_not_awaited()


def test_owner_connection_does_not_require_operator_hostname_allowlist(web):
    _, owner = web.signup("owner@example.com")
    site = web.sites.save(owner, {**web.data, "host": "other.example.com"})
    resolver = AsyncMock(return_value=["8.8.8.8"])
    runner = AsyncMock(return_value=CommandResult(0, b"ok", b""))
    asyncio.run(
        SiteConnector(web.sites, resolver, runner).run(
            site, ssh_command(ConnectionRequest(site.id, site.root))
        )
    )
    resolver.assert_awaited_once_with("other.example.com", 22)
    runner.assert_awaited_once()


def test_private_ip_exception_keeps_account_ownership(web):
    _, owner = web.signup("owner@example.com")
    _, other = web.signup("other@example.com")
    settings = replace(web.settings, allowed_private_ips=("10.0.0.7",))
    settings.validate()
    sites = SiteService(web.store, settings, lambda: web.now[0])
    site = sites.save(owner, web.data)
    resolver = AsyncMock(return_value=["10.0.0.7"])
    runner = AsyncMock(return_value=CommandResult(0, b"ok", b""))
    asyncio.run(SiteConnector(sites, resolver, runner).run(
        site, ssh_command(ConnectionRequest(site.id, site.root))
    ))
    assert runner.await_args.args[0][-2] == "ubuntu@10.0.0.7"
    resolver.reset_mock()
    runner.reset_mock()
    with pytest.raises(WebError) as error:
        asyncio.run(HostedBrowser(sites, SiteConnector(sites, resolver, runner)).diagnose(other, site.id))
    assert error.value.status == 404
    resolver.assert_not_awaited()
    runner.assert_not_awaited()


@pytest.mark.parametrize("address", ["127.0.0.1", "169.254.169.254", "0.0.0.0", "8.8.8.8", "240.0.0.1", "224.0.0.1"])
def test_private_ip_exceptions_cannot_override_prohibited_networks(web, address):
    with pytest.raises(ValueError):
        replace(web.settings, allowed_private_ips=(address,)).validate()


def test_context_owner_revision_and_expiry(web):
    _, owner = web.signup("owner@example.com")
    _, other = web.signup("other@example.com")
    site = web.sites.save(owner, web.data)
    connector = AsyncMock()
    connector.run.return_value = CommandResult(
        0, b'SSHIFT_LIST_V1\0{"version":1,"entries":[]}\0', b""
    )
    factory = SessionFactory(connector.run)

    async def connect(site, connection):
        return await factory(connection)

    connector.connect = connect
    browser = HostedBrowser(web.sites, connector, clock=lambda: web.now[0])
    context = asyncio.run(browser.open(owner, site.id))["context"]
    with pytest.raises(BrowserError):
        asyncio.run(browser.list(other, BrowseRequest(context, "")))
    assert connector.run.await_count == 1
    assert asyncio.run(browser.list(owner, BrowseRequest(context, "")))["entries"] == []
    web.sites.save(owner, {**web.data, "private_key": ""}, site.id)
    with pytest.raises(BrowserError):
        asyncio.run(browser.list(owner, BrowseRequest(context, "")))
    context = asyncio.run(browser.open(owner, site.id))["context"]
    web.now[0] += 600
    with pytest.raises(BrowserError):
        browser.close(owner, context)


@pytest.mark.parametrize("change", ["logout", "revision"])
def test_download_rechecks_hosted_authority_before_emitting_each_chunk(web, change):
    from sshift.ssh_browser import OperationRequest
    from sshift.web_auth import WebError

    _, owner = web.signup("owner@example.com")
    site = web.sites.save(owner, web.data)
    connector = AsyncMock()
    connector.run.return_value = CommandResult(0, b'SSHIFT_LIST_V1\0{"version":1,"entries":[]}\0', b"")
    factory = SessionFactory(connector.run)

    async def connect(site, connection):
        return await factory(connection)

    connector.connect = connect
    browser = HostedBrowser(web.sites, connector, clock=lambda: web.now[0])

    async def run():
        key = (await browser.open(owner, site.id))["context"]
        remote = AsyncMock()
        remote.size = 4

        async def changed():
            if change == "logout":
                web.auth.logout(owner)
            else:
                web.sites.save(owner, {**web.data, "private_key": ""}, site.id)
            return b"data"

        remote.read.side_effect = changed
        factory.sessions[0].open_download = AsyncMock(return_value=remote)
        lease = await browser.download(owner, OperationRequest.parse("download", {"context": key, "path": "file"}))
        try:
            with pytest.raises((BrowserError, WebError)):
                await anext(lease)
        finally:
            await lease.aclose()
        assert key not in browser.bindings and factory.sessions[0].closed == 1
        assert not browser.slot.locked()
        remote.aclose.assert_awaited_once()

    asyncio.run(run())


def test_private_key_timeout_has_no_secret_argv_and_releases_slot(web):
    with patch(
        "sshift.web_sites.subprocess.run", side_effect=subprocess.TimeoutExpired("python", 5)
    ) as run:
        with pytest.raises(WebError) as error:
            private_key(web.data["private_key"], "test-secret")
        assert error.value.code == "key_timeout"
        assert "test-secret" not in str(run.call_args.args[0])
        assert "PRIVATE KEY" not in str(run.call_args.args[0])
        assert "SSHIFT_RESEND_API_KEY" not in run.call_args.kwargs["env"]
    assert "PRIVATE KEY" in private_key(web.data["private_key"])


def test_logout_during_key_validation_prevents_site_write(web):
    _, user = web.signup("owner@example.com")

    def parse(raw, passphrase):
        web.auth.logout(user)
        return raw

    with patch("sshift.web_sites.private_key", side_effect=parse):
        with pytest.raises(WebError) as error:
            web.sites.save(user, web.data)
        assert error.value.status == 401
    assert web.sites.list(user) == []


def test_dns_timeout_and_ssh_failure_close_memory_keys(web):
    _, owner = web.signup("owner@example.com")
    site = web.sites.save(owner, web.data)
    connector = SiteConnector(web.sites, AsyncMock(side_effect=TimeoutError), AsyncMock())
    with pytest.raises(WebError) as error:
        asyncio.run(connector.run(site, ssh_command(ConnectionRequest(site.id, site.root))))
    assert error.value.code == "timeout"
    observed = []

    async def cancelled(command):
        observed.append(command[command.index("-i") + 1])
        raise asyncio.CancelledError

    connector = SiteConnector(web.sites, AsyncMock(return_value=["8.8.8.8"]), cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(connector.run(site, ssh_command(ConnectionRequest(site.id, site.root))))
    assert not Path(observed[0]).exists()


@pytest.mark.parametrize("algorithm", ["rsa", "ecdsa"])
def test_encrypted_openssh_algorithms_and_long_passphrase(algorithm):
    key = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        if algorithm == "rsa"
        else ec.generate_private_key(ec.SECP256R1())
    )
    password = "테스트암호" * 8  # More than 72 bytes; bcrypt KDF does not use hashpw's limit.
    encrypted = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.BestAvailableEncryption(password.encode()),
    ).decode()
    restored = serialization.load_ssh_private_key(private_key(encrypted, password).encode(), None)
    assert restored.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    ) == key.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    with pytest.raises(ValueError):
        private_key(encrypted, password + "wrong")
