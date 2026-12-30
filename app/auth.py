"""Global dashboard authentication.

When ENABLE_AUTH is True every route (except /login, /static, /healthz and
/favicon) requires a signed session cookie. Credential storage and cookie
signing reuse the same scheme as runbook_auth.py.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import time

from app.config import Settings

logger = logging.getLogger("auth")

COOKIE_NAME = "samix_session"

_EPHEMERAL_SECRET = secrets.token_hex(32)


def password_digest(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def _configured_users(settings: Settings) -> dict[str, str]:
    users: dict[str, str] = {}
    for entry in (settings.auth_users or "").split(";"):
        entry = entry.strip()
        if not entry:
            continue
        name, sep, digest = entry.partition("=")
        name, digest = name.strip().lower(), digest.strip().lower()
        if not sep or not name or not digest:
            logger.warning("ignoring malformed AUTH_USERS entry: %r", entry[:32])
            continue
        users[name] = digest

    if settings.auth_user and settings.auth_password:
        users.setdefault(
            settings.auth_user.strip().lower(),
            password_digest(settings.auth_password),
        )
    return users


def is_configured(settings: Settings) -> bool:
    return bool(_configured_users(settings))


_ABSENT_DIGEST = password_digest(secrets.token_hex(32))


def verify_credentials(settings: Settings, user: str, password: str) -> str | None:
    users = _configured_users(settings)
    name = (user or "").strip().lower()
    expected = users.get(name, _ABSENT_DIGEST)
    ok = hmac.compare_digest(expected, password_digest(password or ""))
    return name if (ok and name in users) else None


def _secret(settings: Settings) -> bytes:
    return (settings.auth_secret or _EPHEMERAL_SECRET).encode("utf-8")


def _sign(secret: bytes, payload: str) -> str:
    mac = hmac.new(secret, payload.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")


def issue_token(settings: Settings, user: str) -> str:
    minutes = max(1, int(settings.auth_session_minutes))
    expires = int(time.time()) + minutes * 60
    payload = f"{user}|{expires}"
    return f"{payload}|{_sign(_secret(settings), payload)}"


def read_token(settings: Settings, token: str | None) -> str | None:
    if not token:
        return None
    user, sep1, rest = token.partition("|")
    expires_raw, sep2, signature = rest.partition("|")
    if not (sep1 and sep2 and user and signature):
        return None
    try:
        expires = int(expires_raw)
    except ValueError:
        return None
    if expires < time.time():
        return None
    expected = _sign(_secret(settings), f"{user}|{expires_raw}")
    return user if hmac.compare_digest(expected, signature) else None


def cookie_max_age(settings: Settings) -> int:
    return max(1, int(settings.auth_session_minutes)) * 60
