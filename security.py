import math
import re
import secrets
import threading
from datetime import UTC, datetime, timedelta
from time import monotonic

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError

from errors import ApiError
from schemas import MAX_BIGINT


ISSUER = "device-repair-assistant"
AUDIENCE = "device-repair-api"
TOKEN_LIFETIME = 900
PASSWORDS = PasswordHasher()
DUMMY_HASH = PASSWORDS.hash(secrets.token_hex(32))


def hash_password(password: str) -> str:
    return PASSWORDS.hash(password)


def issue_token(user_id: int, secret: str) -> dict:
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": str(user_id),
            "iss": ISSUER,
            "aud": AUDIENCE,
            "iat": now,
            "exp": now + timedelta(seconds=TOKEN_LIFETIME),
        },
        secret,
        algorithm="HS256",
    )
    return {"access_token": token, "token_type": "bearer", "expires_in": TOKEN_LIFETIME}


def read_token(token: str, secret: str) -> int:
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            audience=AUDIENCE,
            issuer=ISSUER,
            options={"require": ["sub", "iat", "exp", "iss", "aud"]},
        )
        subject = claims["sub"]
        if re.fullmatch("[1-9][0-9]{0,18}", subject) and int(subject) <= MAX_BIGINT:
            return int(subject)
    except jwt.InvalidTokenError:
        pass
    raise ApiError(401, "invalid_token", "会话已失效，请重新登录。")


def check_password(user, password: str) -> None:
    password_hash = user["password_hash"] if user is not None else DUMMY_HASH
    try:
        matched = PASSWORDS.verify(password_hash, password)
    except (VerificationError, ValueError):
        matched = False
    if not matched or user is None or not user["is_active"]:
        raise ApiError(401, "invalid_credentials", "用户名或密码不正确。")


def require_active(actor):
    if actor is None or not actor["is_active"]:
        raise ApiError(401, "invalid_token", "会话已失效，请重新登录。")
    return actor


def require_supervisor(actor) -> None:
    if actor["role"] != "supervisor":
        raise ApiError(403, "forbidden", "需要主管权限。")


class LoginLimit:
    def __init__(self, max_requests: int = 20, window: int = 60) -> None:
        self.max_requests = max_requests
        self.window = window
        self.counts: dict[str, int] = {}
        self.reset_at = 0.0
        self.lock = threading.Lock()

    def retry_after(self, client: str) -> int:
        with self.lock:
            now = monotonic()
            if now >= self.reset_at:
                self.counts.clear()
                self.reset_at = now + self.window
            if self.counts.get(client, 0) >= self.max_requests:
                return max(1, math.ceil(self.reset_at - now))
            self.counts[client] = self.counts.get(client, 0) + 1
            return 0
