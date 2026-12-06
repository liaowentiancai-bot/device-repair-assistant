"""Shared login quota and model admission for one repair deployment."""

import hmac
import ipaddress
import logging
import math
import re
from contextlib import AbstractContextManager, contextmanager
from threading import BoundedSemaphore, Event, Thread
from time import monotonic
from typing import Protocol
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

from errors import ApiError
from security import LoginLimit


logger = logging.getLogger(__name__)

_LOGIN_ATTEMPT = """
local count = redis.call('GET', KEYS[1])
if not count then
    redis.call('SET', KEYS[1], 1, 'PX', ARGV[2])
    return 0
end
local remaining = redis.call('PTTL', KEYS[1])
if remaining < 0 then
    redis.call('PEXPIRE', KEYS[1], ARGV[2])
    remaining = tonumber(ARGV[2])
end
if tonumber(count) >= tonumber(ARGV[1]) then
    return math.max(1, math.ceil(remaining / 1000))
end
redis.call('INCR', KEYS[1])
return 0
"""

_LEASE_CLOCK = """
local instant = redis.call('TIME')
local now = tonumber(instant[1]) * 1000 + math.floor(tonumber(instant[2]) / 1000)
local function set_key_expiry(key)
    local latest = redis.call('ZRANGE', key, -1, -1, 'WITHSCORES')
    redis.call('PEXPIREAT', key, latest[2])
end
"""

_ACQUIRE_SLOT = _LEASE_CLOCK + """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then
    return 0
end
local added = redis.call('ZADD', KEYS[1], 'NX', now + tonumber(ARGV[3]), ARGV[1])
if added == 1 then
    set_key_expiry(KEYS[1])
end
return added
"""

_RENEW_SLOT = _LEASE_CLOCK + """
local deadline = redis.call('ZSCORE', KEYS[1], ARGV[1])
if not deadline or tonumber(deadline) <= now then
    return 0
end
redis.call('ZADD', KEYS[1], 'XX', now + tonumber(ARGV[2]), ARGV[1])
set_key_expiry(KEYS[1])
return 1
"""

_PROTECTED_REDIS_OPTIONS = {
    "socket_timeout", "socket_connect_timeout", "retry_on_timeout", "retry_on_error", "retry",
    "max_connections", "health_check_interval",
}


class Limits(Protocol):
    def login_retry_after(self, client_ip: str) -> int: ...

    def model_slot(self, *, busy_code: str = "model_busy") -> AbstractContextManager[None]: ...

    def check_available(self) -> None: ...

    def close(self) -> None: ...


def _busy(code: str) -> ApiError:
    return ApiError(503, code, "本机模型服务正在处理其他请求，请稍后重试。")


def _unavailable() -> ApiError:
    return ApiError(503, "limits_unavailable", "限流服务暂不可用，请稍后重试。")


class LocalLimits:
    def __init__(self, login_attempts: int, login_window_seconds: int, model_capacity: int):
        self.login = LoginLimit(max_requests=login_attempts, window=login_window_seconds)
        self.models = BoundedSemaphore(model_capacity)

    def login_retry_after(self, client_ip: str) -> int:
        return self.login.retry_after(client_ip)

    @contextmanager
    def model_slot(self, *, busy_code: str = "model_busy"):
        if not self.models.acquire(blocking=False):
            raise _busy(busy_code)
        try:
            yield
        finally:
            self.models.release()

    def check_available(self) -> None:
        pass

    def close(self) -> None:
        pass


class RedisLimits:
    def __init__(
        self,
        client,
        *,
        key_secret: str,
        namespace: str,
        login_attempts: int,
        login_window_seconds: int,
        model_capacity: int,
        model_lease_seconds: float,
    ):
        from redis.exceptions import RedisError

        self._redis = client
        self._redis_error = RedisError
        self._secret = key_secret.encode("utf-8")
        self._prefix = f"{namespace}:limits:"
        self._model_key = f"{self._prefix}models"
        self._login_attempts = login_attempts
        self._login_window_ms = login_window_seconds * 1000
        self._capacity = model_capacity
        self._lease_ms = math.ceil(model_lease_seconds * 1000)
        self._lease_seconds = self._lease_ms / 1000
        self._renew_interval = min(self._lease_seconds / 3, 15)

    def _eval(self, source: str, key: str, *arguments: int | str) -> int:
        try:
            return int(self._redis.eval(source, 1, key, *arguments))
        except self._redis_error:
            raise _unavailable() from None

    def login_retry_after(self, client_ip: str) -> int:
        try:
            address = ipaddress.ip_address(client_ip)
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
                address = address.ipv4_mapped
            client_ip = str(address)
        except ValueError:
            pass
        digest = hmac.digest(self._secret, client_ip.encode("utf-8"), "sha256").hex()
        return self._eval(
            _LOGIN_ATTEMPT, f"{self._prefix}login:{digest}",
            self._login_attempts, self._login_window_ms,
        )

    def _acquire(self, token: str) -> bool:
        return bool(self._eval(_ACQUIRE_SLOT, self._model_key, token, self._capacity, self._lease_ms))

    def _release(self, token: str) -> None:
        try:
            self._redis.zrem(self._model_key, token)
        except self._redis_error:
            logger.warning("Redis model lease release failed. Redis expiry will recover the slot.")

    def _renew_until_done(self, token: str, stopped: Event, lost: Event, confirmed_at: float) -> None:
        interval = self._renew_interval
        while not stopped.wait(interval):
            started = monotonic()
            if started - confirmed_at >= self._lease_seconds:
                lost.set()
                return
            try:
                renewed = self._eval(_RENEW_SLOT, self._model_key, token, self._lease_ms)
            except ApiError:
                interval = min(1, self._renew_interval)
                continue
            if not renewed:
                lost.set()
                return
            confirmed_at = started
            interval = self._renew_interval

    @contextmanager
    def model_slot(self, *, busy_code: str = "model_busy"):
        token = uuid4().hex
        started = monotonic()
        if not self._acquire(token):
            raise _busy(busy_code)
        stopped, lost = Event(), Event()
        try:
            Thread(
                target=self._renew_until_done, args=(token, stopped, lost, started),
                name="repair-model-lease", daemon=True,
            ).start()
            yield
            if lost.is_set():
                raise _unavailable()
        finally:
            stopped.set()
            self._release(token)

    def check_available(self) -> None:
        try:
            reachable = self._redis.ping()
        except self._redis_error:
            raise _unavailable() from None
        if not reachable:
            raise _unavailable()

    def close(self) -> None:
        self._redis.close()


def create_limits(
    redis_url: str | None,
    *,
    key_secret: str,
    namespace: str = "device-repair",
    login_attempts: int = 20,
    login_window_seconds: int = 60,
    model_capacity: int = 2,
    model_lease_seconds: float = 240,
    redis_timeout_seconds: float = 0.75,
) -> Limits:
    if any(type(value) is not int or value < 1 for value in (login_attempts, login_window_seconds, model_capacity)):
        raise ValueError("登录配额、窗口及模型并发额度须为正整数。")
    if redis_url is None:
        return LocalLimits(login_attempts, login_window_seconds, model_capacity)
    address = urlsplit(redis_url)
    if address.scheme not in {"redis", "rediss"} or not address.hostname or address.fragment:
        raise ValueError("REPAIR_REDIS_URL 须为有效的 redis:// 或 rediss:// URL。")
    if _PROTECTED_REDIS_OPTIONS.intersection(key for key, _ in parse_qsl(address.query, keep_blank_values=True)):
        raise ValueError("Redis URL 的连接超时、重试及连接池设置由应用统一配置。")
    if not key_secret or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,79}", namespace):
        raise ValueError("配置 Redis 须提供共享签名密钥和有效 REPAIR_REDIS_NAMESPACE。")
    if not math.isfinite(redis_timeout_seconds) or not 0 < redis_timeout_seconds <= 5:
        raise ValueError("Redis 超时须在 0 至 5 秒之间。")
    if not math.isfinite(model_lease_seconds) or not model_lease_seconds > 2 * redis_timeout_seconds:
        raise ValueError("模型租约须长于两次 Redis 操作超时。")

    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    client = Redis.from_url(
        redis_url,
        socket_timeout=redis_timeout_seconds,
        socket_connect_timeout=redis_timeout_seconds,
        retry=Retry(NoBackoff(), 0),
        max_connections=64,
    )
    return RedisLimits(
        client, key_secret=key_secret, namespace=namespace,
        login_attempts=login_attempts, login_window_seconds=login_window_seconds,
        model_capacity=model_capacity, model_lease_seconds=model_lease_seconds,
    )
