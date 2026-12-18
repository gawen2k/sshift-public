"""Explicit, independent hosted configuration; never inherit another app's secrets."""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet


def email_address(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("이메일 주소를 확인하세요.")
    value = value.strip().lower()
    if len(value) > 254 or not re.fullmatch(
        r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,63}", value
    ):
        raise ValueError("이메일 주소를 확인하세요.")
    return value


@dataclass(frozen=True)
class WebSettings:
    state_dir: Path
    admin_email: str
    secret: str = field(repr=False)
    credential_key: str = field(repr=False)
    mail_key: str = field(repr=False)
    mail_from: str
    origin: str = "https://sshift.example.com"
    allowed_private_ips: tuple[str, ...] = ()
    proxy_mode: str = "direct"

    def validate(self) -> None:
        for address in self.allowed_private_ips:
            ip = ipaddress.ip_address(address)
            if (
                not ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_unspecified
                or ip.is_reserved
                or ip.is_multicast
            ):
                raise ValueError("사설망 예외는 명시한 사설 IP만 사용하세요.")
        if self.proxy_mode not in {"direct", "cloudflare", "forwarded"}:
            raise ValueError("SSHIFT 프록시 종류를 확인하세요.")
        parsed = urlsplit(self.origin)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("웹 공개 주소는 경로 없는 HTTPS 주소여야 합니다.")
        if len(self.secret.encode()) < 32 or not self.mail_key or not self.credential_key:
            raise ValueError("SSHIFT 전용 인증·암호화·메일 설정이 필요합니다.")
        Fernet(self.credential_key.encode())
        if any(char in self.mail_key for char in "\r\n"):
            raise ValueError("메일 발송 키 형식을 확인하세요.")
        email_address(self.admin_email)
        email_address(self.mail_from)
        if self.admin_email != email_address(self.admin_email):
            raise ValueError("관리자 이메일을 소문자로 정규화하세요.")
        if parsed.netloc != parsed.hostname and parsed.netloc != f"{parsed.hostname}:443":
            raise ValueError("웹 공개 주소는 HTTPS 기본 포트를 사용하세요.")
        if not self.state_dir.is_absolute():
            raise ValueError("SSHIFT 상태 경로는 저장소 밖의 절대 경로여야 합니다.")
        if ".." in self.state_dir.parts or any(
            (parent / ".git").exists() for parent in (self.state_dir, *self.state_dir.parents)
        ):
            raise ValueError("SSHIFT 운영 상태는 Git 저장소 밖에 보관하세요.")
        # Installed wheels and editable worktrees both reject credential storage in Git.
        for parent in (Path(__file__).resolve().parent, *Path(__file__).resolve().parents):
            if (parent / ".git").exists() and self.state_dir.is_relative_to(parent):
                raise ValueError("SSHIFT 운영 상태·개인 키는 Git 저장소 밖에 보관하세요.")

    @classmethod
    def from_environment(cls) -> WebSettings:
        settings = cls(
            state_dir=Path(os.environ.get("SSHIFT_STATE_DIR", "")),
            admin_email=email_address(os.environ.get("SSHIFT_ADMIN_EMAIL", "")),
            secret=os.environ.get("SSHIFT_AUTH_SECRET", ""),
            credential_key=os.environ.get("SSHIFT_CREDENTIAL_KEY", ""),
            mail_key=os.environ.get("SSHIFT_RESEND_API_KEY", ""),
            mail_from=os.environ.get("SSHIFT_EMAIL_FROM", ""),
            origin=os.environ.get("SSHIFT_PUBLIC_ORIGIN", "https://sshift.example.com"),
            proxy_mode=os.environ.get("SSHIFT_PROXY_MODE", "direct"),
            allowed_private_ips=tuple(
                x.strip().lower()
                for x in os.environ.get("SSHIFT_SSH_ALLOWED_PRIVATE_IPS", "").split(",")
                if x.strip()
            ),
        )
        settings.validate()
        return settings
