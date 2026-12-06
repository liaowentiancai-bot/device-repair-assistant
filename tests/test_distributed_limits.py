import os
import socket
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import monotonic, sleep
from uuid import uuid4

import pytest

from distributed_limits import create_limits
from errors import ApiError


KEY = "test-only-shared-signing-key"
ADDRESS = "192.0.2.42"


def assert_error(error, code, status=503):
    assert error.value.status_code == status
    assert error.value.code == code


def test_local_login_quota_is_distinct_from_model_capacity():
    limits = create_limits(None, key_secret="", login_attempts=1, model_capacity=1)
    try:
        assert limits.login_retry_after(ADDRESS) == 0
        with limits.model_slot():
            assert limits.login_retry_after(ADDRESS) > 0
            assert limits.login_retry_after("192.0.2.43") == 0
            with pytest.raises(ApiError) as busy:
                with limits.model_slot(busy_code="agent_busy"):
                    pytest.fail("model capacity exceeded")
            assert_error(busy, "agent_busy")
        with limits.model_slot():
            pass
        limits.check_available()
    finally:
        limits.close()


def test_only_unset_redis_configuration_selects_local_mode():
    with pytest.raises(ValueError, match="REPAIR_REDIS_URL"):
        create_limits("", key_secret=KEY)


def test_configured_unreachable_redis_fails_closed_and_quickly():
    pytest.importorskip("redis")
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
        limits = create_limits(
            f"redis://127.0.0.1:{port}/0", key_secret=KEY, redis_timeout_seconds=0.15,
        )
        start = monotonic()
        try:
            with pytest.raises(ApiError) as login:
                limits.login_retry_after(ADDRESS)
            assert_error(login, "limits_unavailable")
            with pytest.raises(ApiError) as model:
                with limits.model_slot():
                    pytest.fail("model admitted without Redis")
            assert_error(model, "limits_unavailable")
            with pytest.raises(ApiError) as readiness:
                limits.check_available()
            assert_error(readiness, "limits_unavailable")
        finally:
            limits.close()
        assert monotonic() - start < 3


@pytest.fixture
def redis_pair():
    redis_url = os.getenv("REPAIR_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("set REPAIR_TEST_REDIS_URL for shared Redis tests")
    pytest.importorskip("redis")
    namespace = "repair-pytest-" + uuid4().hex
    options = {
        "key_secret": KEY, "namespace": namespace, "login_attempts": 2, "login_window_seconds": 1,
        "model_capacity": 1, "model_lease_seconds": 0.9, "redis_timeout_seconds": 0.2,
    }
    left = create_limits(redis_url, **options)
    right = create_limits(redis_url, **options)
    try:
        left.check_available()
        right.check_available()
        yield left, right, namespace
    finally:
        left.close()
        right.close()


def test_redis_login_quota_is_atomic_cross_instance_with_hashed_ip(redis_pair):
    left, right, namespace = redis_pair
    barrier = Barrier(4)

    def attempt(index):
        barrier.wait(timeout=5)
        return (left if index % 2 == 0 else right).login_retry_after(ADDRESS)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(attempt, range(4)))
    assert sorted(results) == [0, 0, 1, 1]
    # An IPv4-mapped representation belongs to the same bucket.
    assert right.login_retry_after("::ffff:" + ADDRESS) == 1
    keys = list(left._redis.scan_iter(match=f"{namespace}:limits:login:*"))
    assert len(keys) == 1
    assert ADDRESS.encode() not in keys[0]
    assert len(keys[0].rsplit(b":", 1)[-1]) == 64

    sleep(1.05)
    assert right.login_retry_after(ADDRESS) == 0


def test_redis_slot_renews_and_releases_after_callback_failure(redis_pair):
    left, right, _ = redis_pair
    with pytest.raises(ValueError, match="model failure"):
        with left.model_slot():
            sleep(1.1)
            with pytest.raises(ApiError) as busy:
                with right.model_slot():
                    pytest.fail("running permit expired despite renewal")
            assert_error(busy, "model_busy")
            raise ValueError("model failure")

    with right.model_slot():
        with pytest.raises(ApiError) as busy:
            with left.model_slot():
                pytest.fail("a second instance exceeded the shared budget")
        assert_error(busy, "model_busy")


def test_redis_expired_worker_slot_recovers_and_late_release_is_owner_scoped(redis_pair):
    left, right, _ = redis_pair
    assert left._acquire("stopped-worker")
    assert not right._acquire("contender")
    deadline = monotonic() + 4
    while not right._acquire("contender"):
        assert monotonic() < deadline
        sleep(0.05)
    try:
        left._release("stopped-worker")
        with pytest.raises(ApiError) as busy:
            with left.model_slot():
                pytest.fail("former owner release removed a newer permit")
        assert_error(busy, "model_busy")
    finally:
        right._release("contender")
    with left.model_slot():
        pass
