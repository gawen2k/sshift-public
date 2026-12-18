"""Passwordless email authentication, opaque sessions and account administration."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.client
import json
import secrets
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sshift.web_settings import WebSettings, email_address
from sshift.web_store import WebStore

OTP_TTL = 300
OTP_ATTEMPTS = 5
SESSION_IDLE = 12 * 3600
SESSION_MAX = 7 * 86400
COOKIE = "__Host-sshift-session"


class WebError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        self.code, self.message, self.status = code, message, status
        super().__init__(message)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class User:
    id: str
    email: str
    display_name: str
    role: str
    csrf: str
    session: str


def require_session(db: sqlite3.Connection, user: User, now: int) -> None:
    row = db.execute(
        "SELECT 1 FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.digest=? AND u.id=? AND u.status='active' AND u.epoch=s.epoch AND s.created>? AND s.seen>?",
        (user.session, user.id, now - SESSION_MAX, now - SESSION_IDLE),
    ).fetchone()
    if row is None:
        raise WebError("login_required", "이메일 인증으로 다시 로그인하세요.", 401)


class ResendMailer:
    def __init__(self, settings: WebSettings) -> None:
        self.settings = settings

    def _send(self, email: str, code: str) -> None:
        connection = http.client.HTTPSConnection("api.resend.com", timeout=10)
        try:
            connection.request(
                "POST",
                "/emails",
                body=json.dumps(
                    {
                        "from": self.settings.mail_from,
                        "to": [email],
                        "subject": "SSHIFT 이메일 인증 코드",
                        "text": f"SSHIFT 인증 코드\n\n{code}\n\n5분 안에 입력하세요. 본인이 요청하지 않았다면 무시하세요.",
                    }
                ).encode(),
                headers={
                    "Authorization": f"Bearer {self.settings.mail_key}",
                    "Content-Type": "application/json",
                },
            )
            response = connection.getresponse()
            if response.status != 200 or len(response.read(4097)) > 4096:
                raise WebError(
                    "mail_unavailable",
                    "인증 메일 발송을 완료하지 못했습니다. 잠시 후 다시 시도하세요.",
                    503,
                )
        except (OSError, http.client.HTTPException):
            raise WebError(
                "mail_unavailable",
                "인증 메일 발송을 완료하지 못했습니다. 잠시 후 다시 시도하세요.",
                503,
            ) from None
        finally:
            connection.close()

    async def __call__(self, email: str, code: str) -> None:
        await asyncio.to_thread(self._send, email, code)


class AuthService:
    def __init__(
        self,
        store: WebStore,
        settings: WebSettings,
        sender: Callable[[str, str], Awaitable[None]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store, self.settings, self.sender, self.clock = store, settings, sender, clock

    def _hash(self, purpose: str, value: str) -> str:
        return hmac.new(
            self.settings.secret.encode(), f"{purpose}\0{value}".encode(), hashlib.sha256
        ).hexdigest()

    async def request(self, raw_email: object, purpose: object, ip: str) -> None:
        email = email_address(raw_email)
        if purpose not in ("login", "signup"):
            raise ValueError("인증 요청을 확인하세요.")
        now = int(self.clock())
        challenge = uuid.uuid4().hex
        code = f"{secrets.randbelow(1000000):06d}"
        with self.store.transaction() as db:
            db.execute("DELETE FROM rate_events WHERE at<=?", (now - 3600,))
            db.execute("DELETE FROM challenges WHERE expires<=?", (now,))
            keys = (self._hash("email", email), self._hash("ip", ip))
            events = [
                db.execute("SELECT at FROM rate_events WHERE key=? ORDER BY at", (key,)).fetchall()
                for key in keys
            ]
            if (
                (events[0] and now - events[0][-1][0] < 60)
                or len(events[0]) >= 5
                or len(events[1]) >= 20
                or db.execute("SELECT count(*) FROM rate_events").fetchone()[0] >= 10000
            ):
                return  # Same outward response for unknown, disabled and rate-limited accounts.
            db.executemany("INSERT INTO rate_events VALUES (?,?)", [(key, now) for key in keys])
            user = db.execute("SELECT status FROM users WHERE email=?", (email,)).fetchone()
            if (purpose == "login" and (user is None or user[0] != "active")) or (
                purpose == "signup" and user is not None
            ):
                return
            db.execute("DELETE FROM challenges WHERE email=? AND purpose=?", (email, purpose))
            db.execute(
                "INSERT INTO challenges (id,email,purpose,digest,expires) VALUES (?,?,?,?,?)",
                (challenge, email, purpose, self._hash(challenge, code), now + OTP_TTL),
            )
        try:
            await self.sender(email, code)
        except BaseException:
            with self.store.transaction() as db:
                db.execute("DELETE FROM challenges WHERE id=?", (challenge,))
            raise

    def verify(self, raw_email: object, purpose: object, code: object) -> tuple[str, User]:
        email = email_address(raw_email)
        if purpose not in ("login", "signup") or not isinstance(code, str) or len(code) > 32:
            raise ValueError("인증 입력을 확인하세요.")
        now = int(self.clock())
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        user = None
        with self.store.transaction() as db:
            challenge = db.execute(
                "SELECT * FROM challenges WHERE email=? AND purpose=?", (email, purpose)
            ).fetchone()
            if (
                challenge is not None
                and challenge["expires"] > now
                and challenge["attempts"] < OTP_ATTEMPTS
            ):
                db.execute(
                    "UPDATE challenges SET attempts=attempts+1 WHERE id=?", (challenge["id"],)
                )
                if hmac.compare_digest(challenge["digest"], self._hash(challenge["id"], code)):
                    db.execute("DELETE FROM challenges WHERE id=?", (challenge["id"],))
                    user = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
                    if purpose == "signup" and user is None:
                        db.execute(
                            "INSERT INTO users (id,email,role,created) VALUES (?,?,?,?)",
                            (
                                uuid.uuid4().hex,
                                email,
                                "admin" if email == self.settings.admin_email else "member",
                                now,
                            ),
                        )
                        user = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
                    if user is not None and user["status"] == "active":
                        db.execute(
                            "DELETE FROM sessions WHERE created<=? OR seen<=?",
                            (now - SESSION_MAX, now - SESSION_IDLE),
                        )
                        # Bound active sessions per account even after repeated successful logins.
                        db.execute(
                            "DELETE FROM sessions WHERE user_id=? AND digest NOT IN (SELECT digest FROM sessions WHERE user_id=? ORDER BY created DESC LIMIT 9)",
                            (user["id"], user["id"]),
                        )
                        db.execute(
                            "INSERT INTO sessions VALUES (?,?,?,?,?,?)",
                            (digest(token), user["id"], user["epoch"], csrf, now, now),
                        )
                        db.execute("UPDATE users SET last_login=? WHERE id=?", (now, user["id"]))
                    else:
                        user = None
        if user is None:
            raise WebError("invalid_code", "인증 코드가 유효하지 않거나 만료되었습니다.", 401)
        return token, User(
            user["id"], email, user["display_name"], user["role"], csrf, digest(token)
        )

    def current(self, token: str | None) -> User:
        now = int(self.clock())
        if token is None or len(token) > 100:
            raise WebError("login_required", "이메일 인증으로 로그인하세요.", 401)
        hashed = digest(token)
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT s.*,u.email,u.display_name,u.role,u.status,u.epoch AS live_epoch FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.digest=?",
                (hashed,),
            ).fetchone()
            if (
                row is None
                or row["status"] != "active"
                or row["epoch"] != row["live_epoch"]
                or row["created"] + SESSION_MAX <= now
                or row["seen"] + SESSION_IDLE <= now
            ):
                db.execute("DELETE FROM sessions WHERE digest=?", (hashed,))
                valid = None
            else:
                db.execute("UPDATE sessions SET seen=? WHERE digest=?", (now, hashed))
                valid = User(
                    row["user_id"],
                    row["email"],
                    row["display_name"],
                    row["role"],
                    row["csrf"],
                    hashed,
                )
        if valid is None:
            raise WebError("login_required", "이메일 인증으로 다시 로그인하세요.", 401)
        return valid

    def logout(self, user: User, *, all_sessions: bool = False) -> None:
        with self.store.transaction() as db:
            if all_sessions:
                db.execute("UPDATE users SET epoch=epoch+1 WHERE id=?", (user.id,))
                db.execute("DELETE FROM sessions WHERE user_id=?", (user.id,))
            else:
                db.execute("DELETE FROM sessions WHERE digest=?", (user.session,))

    def profile(self, user: User, name: object) -> None:
        if not isinstance(name, str) or len(name) > 80 or any(ord(char) < 32 for char in name):
            raise ValueError("표시 이름은 80자 이내로 입력하세요.")
        with self.store.transaction() as db:
            require_session(db, user, int(self.clock()))
            db.execute("UPDATE users SET display_name=? WHERE id=?", (name.strip(), user.id))

    def users(self, user: User) -> list[dict[str, object]]:
        if user.role != "admin":
            raise WebError("forbidden", "관리자 권한이 필요합니다.", 403)
        with self.store.transaction() as db:
            require_session(db, user, int(self.clock()))
            return [
                dict(row)
                for row in db.execute(
                    "SELECT id,email,display_name,role,status,created,last_login FROM users ORDER BY created LIMIT 500"
                )
            ]

    def update_user(self, admin: User, user_id: str, status: object, role: object) -> None:
        if admin.role != "admin":
            raise WebError("forbidden", "관리자 권한이 필요합니다.", 403)
        if status not in ("active", "disabled") or role not in ("admin", "member"):
            raise ValueError("계정 상태와 역할을 확인하세요.")
        with self.store.transaction() as db:
            active_admin = db.execute(
                "SELECT 1 FROM users u JOIN sessions s ON s.user_id=u.id WHERE u.id=? AND u.role='admin' AND u.status='active' AND u.epoch=s.epoch AND s.digest=? AND s.created>? AND s.seen>?",
                (
                    admin.id,
                    admin.session,
                    int(self.clock()) - SESSION_MAX,
                    int(self.clock()) - SESSION_IDLE,
                ),
            ).fetchone()
            if active_admin is None:
                raise WebError("forbidden", "관리자 권한이 필요합니다.", 403)
            row = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            if row is None:
                raise WebError("not_found", "계정을 찾을 수 없습니다.", 404)
            if (
                row["role"] == "admin"
                and row["status"] == "active"
                and (role != "admin" or status != "active")
                and db.execute(
                    "SELECT count(*) FROM users WHERE role='admin' AND status='active'"
                ).fetchone()[0]
                <= 1
            ):
                raise WebError(
                    "last_admin", "마지막 활성 관리자는 비활성화하거나 강등할 수 없습니다.", 409
                )
            db.execute(
                "UPDATE users SET role=?,status=?,epoch=epoch+1 WHERE id=?", (role, status, user_id)
            )
            db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
