"""Dedicated temporary state and generated test keys for hosted-mode tests."""

import asyncio
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from sshift.web_auth import AuthService
from sshift.web_settings import WebSettings
from sshift.web_sites import SiteService
from sshift.web_store import WebStore


@pytest.fixture
def web(tmp_path):
    settings = WebSettings(
        tmp_path / "state",
        "admin@example.com",
        "a" * 48,
        Fernet.generate_key().decode(),
        "test-only-mail-key",
        "sshift@example.com",
    )
    now = [10000.0]
    sent = []

    async def mail(email, code):
        sent.append((email, code))

    settings.validate()
    store = WebStore(settings.state_dir)
    auth = AuthService(store, settings, mail, lambda: now[0])
    sites = SiteService(store, settings, lambda: now[0])

    def signup(email):
        asyncio.run(auth.request(email, "signup", email))
        return auth.verify(email, "signup", sent[-1][1])

    private = ed25519.Ed25519PrivateKey.generate()
    key = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode()
    pub = (
        ed25519.Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
        .decode()
    )
    data = {
        "name": "테스트 서버",
        "host": "oci.example.com",
        "port": 22,
        "username": "ubuntu",
        "root": "/srv/project",
        "host_key": pub,
        "private_key": key,
        "passphrase": "",
    }
    return SimpleNamespace(
        settings=settings,
        now=now,
        sent=sent,
        mail=mail,
        store=store,
        auth=auth,
        sites=sites,
        signup=signup,
        data=data,
        private=private,
    )
