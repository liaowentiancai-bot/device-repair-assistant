from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep

import pytest
from psycopg.errors import UniqueViolation
from psycopg_pool import PoolTimeout, TooManyRequests

from database import Database, DatabaseUnavailable, PoolSettings


def test_pool_configuration_reads_bounds_and_direct_switch(monkeypatch):
    monkeypatch.setenv("REPAIR_DB_MODE", "pool")
    monkeypatch.setenv("REPAIR_DB_POOL_MIN_SIZE", "0")
    monkeypatch.setenv("REPAIR_DB_POOL_MAX_SIZE", "3")
    monkeypatch.setenv("REPAIR_DB_POOL_WAIT_SECONDS", "0.5")
    monkeypatch.setenv("REPAIR_DB_POOL_MAX_WAITING", "4")
    assert PoolSettings.from_env() == PoolSettings(min_size=0, max_size=3, wait_seconds=0.5, max_waiting=4)

    monkeypatch.setenv("REPAIR_DB_POOL_MAX_WAITING", "0")
    with pytest.raises(ValueError, match="等待队列"):
        PoolSettings.from_env()

    monkeypatch.setenv("REPAIR_DB_MODE", "direct")
    assert PoolSettings.from_env().mode == "direct"


@pytest.fixture
def single_connection_pool(db_url):
    database = Database(db_url, settings=PoolSettings(min_size=1, max_size=1))
    database.open()
    try:
        yield database
    finally:
        database.close()


def test_pool_reuses_transactions_and_rolls_back_failed_writes(single_connection_pool):
    database = single_connection_pool
    database.check_schema()
    with database.connect() as connection:
        backend_pid = connection.info.backend_pid
        connection.execute("CREATE TABLE public.pool_test_records (id integer PRIMARY KEY)")
        connection.execute("INSERT INTO public.pool_test_records VALUES (1)")

    with pytest.raises(UniqueViolation), database.connect() as connection:
        connection.execute("INSERT INTO public.pool_test_records VALUES (2)")
        connection.execute("INSERT INTO public.pool_test_records VALUES (1)")

    with database.connect() as connection:
        assert connection.info.backend_pid == backend_pid
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        assert connection.execute("SELECT id FROM public.pool_test_records").fetchall() == [{"id": 1}]

    with database.connect() as connection:
        row = connection.execute(
            """SELECT current_setting('transaction_isolation') AS isolation,
                      current_setting('transaction_read_only') AS read_only,
                      current_setting('lock_timeout') AS lock_timeout,
                      current_setting('TimeZone') AS timezone"""
        ).fetchone()
        assert row == {"isolation": "read committed", "read_only": "off", "lock_timeout": "5s", "timezone": "UTC"}
    assert database.stats()["pool_available"] == 1


def test_pool_wait_timeout_returns_a_retriable_error(db_url):
    database = Database(db_url, settings=PoolSettings(min_size=0, max_size=1, wait_seconds=1))
    database.open()
    try:
        with database.connect() as holder:
            backend_pid = holder.info.backend_pid
            with pytest.raises(DatabaseUnavailable) as exceeded, database.connect():
                pytest.fail("checkout must wait when the only connection is in use")
            assert isinstance(exceeded.value.__cause__, PoolTimeout)

        with database.connect() as returned:
            assert returned.info.backend_pid == backend_pid
        assert database.stats()["requests_errors"] >= 1
    finally:
        database.close()


def test_pool_bounds_queued_requests(db_url):
    database = Database(db_url, settings=PoolSettings(min_size=1, max_size=1, max_waiting=1))

    def checkout() -> int:
        with database.connect() as connection:
            return connection.info.backend_pid

    database.open()
    try:
        with ThreadPoolExecutor(max_workers=1) as worker:
            with database.connect() as holder:
                waiting = worker.submit(checkout)
                deadline = monotonic() + 1
                while database.stats()["requests_waiting"] != 1 and monotonic() < deadline:
                    sleep(0.005)
                assert database.stats()["requests_waiting"] == 1
                with pytest.raises(DatabaseUnavailable) as exceeded, database.connect():
                    pytest.fail("checkout must reject when the only queue slot is occupied")
                assert isinstance(exceeded.value.__cause__, TooManyRequests)
                backend_pid = holder.info.backend_pid
            assert waiting.result(timeout=3) == backend_pid
    finally:
        database.close()


def test_direct_mode_keeps_standalone_transactions(db_url):
    database = Database(db_url, settings=PoolSettings(mode="direct"))
    database.open()
    try:
        database.check_schema()
        with database.connect() as first, database.connect() as second:
            assert first.info.backend_pid != second.info.backend_pid
        assert database.stats() == {}
    finally:
        database.close()
