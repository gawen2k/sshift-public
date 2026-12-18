"""Proxy trust preserves per-visitor OTP limits without trusting arbitrary headers."""

from dataclasses import replace

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from sshift.web_app import client_ip, create_app

ORIGIN = "https://sshift.example.com"


def request(peer, headers):
    return Request({"type": "http", "client": (peer, 1234), "headers": headers})


def test_cloudflare_ignores_spoofed_forwarded_ip():
    incoming = request(
        "127.0.0.1",
        [(b"cf-connecting-ip", b"2001:db8::7"), (b"x-forwarded-for", b"1.2.3.4")],
    )
    assert client_ip(incoming, "cloudflare") == "2001:db8::7"
    assert client_ip(incoming, "direct") == "127.0.0.1"
    assert client_ip(request("198.51.100.8", incoming.scope["headers"]), "cloudflare") == (
        "198.51.100.8"
    )


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [(b"cf-connecting-ip", b"not-an-ip")],
        [(b"cf-connecting-ip", b"1.2.3.4, 5.6.7.8")],
        [(b"cf-connecting-ip", b"1.2.3.4"), (b"cf-connecting-ip", b"5.6.7.8")],
        [(b"x-forwarded-for", b"1.2.3.4")],
    ],
)
def test_missing_ambiguous_or_invalid_cloudflare_ip_is_rejected(headers):
    with pytest.raises(ValueError):
        client_ip(request("127.0.0.1", headers), "cloudflare")


def test_forwarded_proxy_requires_single_ip():
    assert client_ip(request("127.0.0.1", [(b"x-forwarded-for", b"1.2.3.4")]), "forwarded") == (
        "1.2.3.4"
    )
    with pytest.raises(ValueError):
        client_ip(request("127.0.0.1", [(b"x-forwarded-for", b"1.2.3.4, 5.6.7.8")]), "forwarded")


def test_auth_route_applies_limits_to_cloudflare_visitor(web):
    settings = replace(web.settings, proxy_mode="cloudflare")
    app = create_app(settings, sender=web.mail, clock=lambda: web.now[0])

    @app.middleware("http")
    async def connector_peer(incoming, call_next):
        incoming.scope["client"] = ("127.0.0.1", 1234)
        return await call_next(incoming)

    with TestClient(app, base_url=ORIGIN, headers={"X-Forwarded-Proto": "https"}) as client:
        assert client.post(
            "/api/auth/request",
            json={"email": "user@example.com", "purpose": "signup"},
            headers={"Origin": ORIGIN},
        ).status_code == 400
        assert web.sent == []
        assert client.post(
            "/api/auth/request",
            json={"email": "user@example.com", "purpose": "signup"},
            headers={"Origin": ORIGIN, "CF-Connecting-IP": "198.51.100.7"},
        ).status_code == 200
        with app.state.auth.store.connect() as db:
            assert db.execute(
                "SELECT COUNT(*) FROM rate_events WHERE key = ?",
                (app.state.auth._hash("ip", "198.51.100.7"),),
            ).fetchone()[0] == 1


def test_invalid_proxy_mode_fails_configuration(web):
    with pytest.raises(ValueError):
        replace(web.settings, proxy_mode="unknown").validate()


@pytest.mark.parametrize("proxy_mode", ["cloudflare", "forwarded"])
def test_proxy_enforces_https_before_authentication(web, proxy_mode):
    app = create_app(replace(web.settings, proxy_mode=proxy_mode), sender=web.mail)

    @app.middleware("http")
    async def connector_peer(incoming, call_next):
        incoming.scope["client"] = ("127.0.0.1", 1234)
        return await call_next(incoming)

    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        for headers in (
            [],
            [("X-Forwarded-Proto", "ftp")],
            [("X-Forwarded-Proto", "https"), ("X-Forwarded-Proto", "http")],
        ):
            assert client.get("/", headers=headers).status_code == 403
        redirect = client.get("/", headers={"X-Forwarded-Proto": "http"})
        assert redirect.status_code == 308 and redirect.headers["location"] == ORIGIN + "/"
        assert client.get("/", headers={"X-Forwarded-Proto": "https"}).status_code == 200
        assert client.post(
            "/api/auth/request",
            json={"email": "user@example.com", "purpose": "signup"},
            headers={"Origin": ORIGIN, "X-Forwarded-Proto": "http", "CF-Connecting-IP": "1.2.3.4"},
        ).status_code == 403
        assert web.sent == []
        assert client.get("/api/health", headers={"X-Forwarded-Proto": "http"}).status_code == 308


def test_remote_peer_cannot_assert_https(web):
    app = create_app(replace(web.settings, proxy_mode="cloudflare"), sender=web.mail)
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/", headers={"X-Forwarded-Proto": "https"}).status_code == 403


@pytest.mark.parametrize("proxy_mode", ["cloudflare", "forwarded"])
def test_external_entry_navigation_keeps_https_proxy_boundary(web, proxy_mode):
    app = create_app(replace(web.settings, proxy_mode=proxy_mode), sender=web.mail)

    @app.middleware("http")
    async def connector_peer(incoming, call_next):
        incoming.scope["client"] = ("127.0.0.1", 1234)
        return await call_next(incoming)

    navigation = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                  "Sec-Fetch-Dest": "document"}
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        assert client.get("/", headers=navigation).status_code == 403
        redirect = client.get("/", headers={**navigation, "X-Forwarded-Proto": "http"})
        assert redirect.status_code == 308 and redirect.headers["location"] == ORIGIN + "/"
        page = client.get("/", headers={**navigation, "X-Forwarded-Proto": "https"})
        assert page.status_code == 200 and 'id="auth-panel"' in page.text
        assert client.get(
            "/api/account", headers={**navigation, "X-Forwarded-Proto": "https"}
        ).status_code == 403
        duplicate = [*navigation.items(), ("X-Forwarded-Proto", "https"),
                     ("X-Forwarded-Proto", "http")]
        assert client.get("/", headers=duplicate).status_code == 403

    untrusted = create_app(replace(web.settings, proxy_mode=proxy_mode), sender=web.mail)
    with TestClient(untrusted, base_url=ORIGIN, headers={**navigation,
                                                      "X-Forwarded-Proto": "https"}) as client:
        assert client.get("/").status_code == 403
    assert web.sent == []
