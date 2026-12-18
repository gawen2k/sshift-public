"""Exercise persistent email-code/session boundaries without sending mail."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

from sshift.web_auth import SESSION_IDLE, SESSION_MAX, AuthService, ResendMailer, WebError
from sshift.web_store import WebStore


def test_signup_login_code_and_session_hashes(web):
    token, user = web.signup("ADMIN@example.com")
    assert user.role == "admin" and user.email == "admin@example.com"
    assert web.auth.current(token).id == user.id
    with web.store.connect() as db:
        assert db.execute("SELECT count(*) FROM challenges").fetchone()[0] == 0
        assert token != db.execute("SELECT digest FROM sessions").fetchone()[0]
    with pytest.raises(WebError, match="유효하지"):
        web.auth.verify(user.email, "signup", web.sent[-1][1])
    web.now[0] += 60
    asyncio.run(web.auth.request(user.email, "login", "test-ip"))
    with web.store.connect() as db:
        assert db.execute("SELECT digest FROM challenges").fetchone()[0] != web.sent[-1][1]
    second, same = web.auth.verify(user.email, "login", web.sent[-1][1])
    assert second != token and same.id == user.id


def test_attempts_persist_and_expiry_and_latest_code(web):
    asyncio.run(web.auth.request("user@example.com", "signup", "ip"))
    code = web.sent[-1][1]
    wrong = ("1" if code[0] != "1" else "2") + code[1:]
    for _ in range(5):
        with pytest.raises(WebError):
            web.auth.verify("user@example.com", "signup", wrong)
    restarted = AuthService(
        WebStore(web.settings.state_dir), web.settings, web.mail, lambda: web.now[0]
    )
    with pytest.raises(WebError):
        restarted.verify("user@example.com", "signup", code)
    web.now[0] += 60
    asyncio.run(restarted.request("user@example.com", "signup", "ip"))
    new = web.sent[-1][1]
    web.now[0] += 300
    with pytest.raises(WebError):
        restarted.verify("user@example.com", "signup", new)


def test_resend_invalidates_previous_challenge(web):
    with patch("sshift.web_auth.secrets.randbelow", side_effect=[123456, 654321]):
        asyncio.run(web.auth.request("user@example.com", "signup", "ip"))
        web.now[0] += 60
        asyncio.run(web.auth.request("user@example.com", "signup", "ip"))
    with pytest.raises(WebError):
        web.auth.verify("user@example.com", "signup", "123456")
    assert web.auth.verify("user@example.com", "signup", "654321")[1].email == "user@example.com"


def test_simultaneous_verification_is_single_use(web):
    asyncio.run(web.auth.request("user@example.com", "signup", "ip"))

    def verify(_):
        try:
            return web.auth.verify("user@example.com", "signup", web.sent[-1][1])[0]
        except WebError:
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sum(value is not None for value in workers.map(verify, range(2))) == 1


def test_persistent_cooldown_and_hour_limit(web):
    for _ in range(6):
        asyncio.run(web.auth.request("user@example.com", "signup", "ip"))
        web.now[0] += 60
    assert len(web.sent) == 5
    restarted = AuthService(web.store, web.settings, web.mail, lambda: web.now[0])
    asyncio.run(restarted.request("user@example.com", "signup", "another-ip"))
    assert len(web.sent) == 5
    web.now[0] += 3600
    asyncio.run(restarted.request("user@example.com", "signup", "ip"))
    assert len(web.sent) == 6


def test_ip_limit_and_unknown_login_do_not_send(web):
    for i in range(21):
        asyncio.run(web.auth.request(f"u{i}@example.com", "signup", "same-ip"))
    assert len(web.sent) == 20
    asyncio.run(web.auth.request("absent@example.com", "login", "new-ip"))
    assert len(web.sent) == 20


def test_mail_failure_invalidates_challenge(web):
    async def failed(email, code):
        raise WebError("mail_unavailable", "메일 실패", 503)

    web.auth.sender = failed
    with pytest.raises(WebError):
        asyncio.run(web.auth.request("user@example.com", "signup", "ip"))
    with web.store.connect() as db:
        assert db.execute("SELECT count(*) FROM challenges").fetchone()[0] == 0


@pytest.mark.parametrize("elapsed", [SESSION_IDLE, SESSION_MAX])
def test_session_idle_and_absolute_expiration(web, elapsed):
    token, _ = web.signup("user@example.com")
    if elapsed == SESSION_MAX:
        for _ in range(14):
            web.now[0] += SESSION_IDLE - 1
            web.auth.current(token)
        web.now[0] = 10000 + SESSION_MAX
    else:
        web.now[0] += elapsed
    with pytest.raises(WebError):
        web.auth.current(token)


def test_account_admin_revokes_sessions_and_last_admin_guard(web):
    admin_token, admin = web.signup("admin@example.com")
    token, member = web.signup("member@example.com")
    with pytest.raises(WebError):
        web.auth.users(member)
    with pytest.raises(WebError, match="마지막"):
        web.auth.update_user(admin, admin.id, "disabled", "member")
    web.auth.update_user(admin, member.id, "disabled", "member")
    with pytest.raises(WebError):
        web.auth.current(token)
    web.auth.logout(admin, all_sessions=True)
    with pytest.raises(WebError):
        web.auth.current(admin_token)
    with pytest.raises(WebError):
        web.auth.update_user(admin, member.id, "active", "member")


def test_profile_and_single_session_logout(web):
    token, user = web.signup("user@example.com")
    web.auth.profile(user, "테스트 사용자")
    assert web.auth.current(token).display_name == "테스트 사용자"
    web.now[0] += 60
    asyncio.run(web.auth.request(user.email, "login", "ip"))
    second, _ = web.auth.verify(user.email, "login", web.sent[-1][1])
    web.auth.logout(user)
    with pytest.raises(WebError):
        web.auth.current(token)
    assert web.auth.current(second).id == user.id


@pytest.mark.parametrize("status", [200, 302, 429, 500])
def test_resend_https_no_redirect_and_fixed_error(web, status):
    connection = MagicMock()
    connection.getresponse.return_value.status = status
    connection.getresponse.return_value.read.return_value = b'{"id":"test"}'
    with patch("sshift.web_auth.http.client.HTTPSConnection", return_value=connection) as https:
        if status == 200:
            asyncio.run(ResendMailer(web.settings)("user@example.com", "123456"))
        else:
            with pytest.raises(WebError) as error:
                asyncio.run(ResendMailer(web.settings)("user@example.com", "123456"))
            assert "123456" not in str(error.value)
        https.assert_called_once_with("api.resend.com", timeout=10)
        assert connection.request.call_args.args[:2] == ("POST", "/emails")
        connection.close.assert_called_once()


def test_state_outside_git_private_permissions_and_no_symlinks(web, tmp_path):
    insecure = tmp_path / "insecure"
    insecure.mkdir(mode=0o755)
    insecure.chmod(0o755)
    with pytest.raises(ValueError):
        WebStore(insecure)
    link = tmp_path / "linked"
    link.symlink_to(web.settings.state_dir, target_is_directory=True)
    with pytest.raises(ValueError):
        WebStore(link)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    with pytest.raises(ValueError):
        replace(web.settings, state_dir=repo / "state").validate()
    assert web.store.path.stat().st_mode & 0o777 == 0o600
