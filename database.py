import math
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg
from psycopg import IsolationLevel
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.errors import UndefinedTable
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout, TooManyRequests


SCHEMA_REVISION = "20261127_07"


class DatabaseUnavailable(psycopg.OperationalError):
    """The database pool could not supply a connection."""


@dataclass(frozen=True)
class PoolSettings:
    mode: str = "pool"
    min_size: int = 1
    max_size: int = 8
    wait_seconds: float = 2
    max_waiting: int = 32

    def __post_init__(self) -> None:
        if self.mode not in {"pool", "direct"}:
            raise ValueError("REPAIR_DB_MODE 必须是 pool 或 direct")
        if self.max_size < 1 or not 0 <= self.min_size <= self.max_size:
            raise ValueError("数据库连接池大小须满足 0 <= 最小值 <= 最大值，且最大值至少为 1")
        if not math.isfinite(self.wait_seconds) or self.wait_seconds <= 0:
            raise ValueError("数据库连接池等待时间必须为有限正数")
        if self.max_waiting < 1:
            raise ValueError("数据库连接池等待队列上限至少为 1")

    @classmethod
    def from_env(cls) -> "PoolSettings":
        defaults = cls()
        mode = os.environ.get("REPAIR_DB_MODE", defaults.mode)
        if mode == "direct":
            return cls(mode=mode)
        try:
            min_size = int(os.environ.get("REPAIR_DB_POOL_MIN_SIZE", defaults.min_size))
            max_size = int(os.environ.get("REPAIR_DB_POOL_MAX_SIZE", defaults.max_size))
            wait_seconds = float(os.environ.get("REPAIR_DB_POOL_WAIT_SECONDS", defaults.wait_seconds))
            max_waiting = int(os.environ.get("REPAIR_DB_POOL_MAX_WAITING", defaults.max_waiting))
        except ValueError as exc:
            raise ValueError("数据库连接池环境变量必须是数字") from exc
        return cls(mode, min_size, max_size, wait_seconds, max_waiting)


def sqlalchemy_url(database_url: str) -> str:
    """Use the psycopg 3 dialect for native and SQLAlchemy PostgreSQL URLs."""
    for prefix in ("postgresql+psycopg://", "postgresql://", "postgres://"):
        if database_url.startswith(prefix):
            return "postgresql+psycopg://" + database_url.removeprefix(prefix)
    raise ValueError("数据库连接必须使用 PostgreSQL URL")


def _connection_info(database_url: str) -> str:
    url = sqlalchemy_url(database_url).replace("postgresql+psycopg://", "postgresql://", 1)
    settings = conninfo_to_dict(url)
    deployment_options = settings.pop("options", "")
    settings.setdefault("connect_timeout", "5")
    options = f"{deployment_options} -c timezone=UTC -c lock_timeout=5s -c search_path=pg_catalog,public"
    return make_conninfo(**settings, options=options.strip())


def _configure_connection(connection: psycopg.Connection) -> None:
    connection.isolation_level = IsolationLevel.READ_COMMITTED


@contextmanager
def connect(database_url: str) -> Iterator[psycopg.Connection]:
    """Open one standalone transaction for migration, admin, and test callers."""
    with psycopg.connect(_connection_info(database_url), row_factory=dict_row) as connection:
        _configure_connection(connection)
        yield connection


def _verify_schema(connection: psycopg.Connection) -> None:
    if connection.info.server_version < 170000:
        raise RuntimeError("应用需要 PostgreSQL 17 或更高版本")
    try:
        revisions = connection.execute("SELECT version_num FROM public.alembic_version").fetchall()
    except UndefinedTable as exc:
        raise RuntimeError("数据库尚未迁移，请先执行 alembic upgrade head") from exc
    if {row["version_num"] for row in revisions} != {SCHEMA_REVISION}:
        raise RuntimeError(f"数据库结构版本必须为 {SCHEMA_REVISION}，请检查发布迁移")


def check_schema(database_url: str) -> None:
    """Verify a deployment database through a standalone connection."""
    with connect(database_url) as connection:
        _verify_schema(connection)


class Database:
    """Lease one connection per API transaction within an application lifespan."""

    def __init__(self, database_url: str, *, settings: PoolSettings | None = None) -> None:
        self.database_url = database_url
        self.settings = settings if settings is not None else PoolSettings.from_env()
        self._pool: ConnectionPool | None = None

    def open(self) -> None:
        if self.settings.mode == "direct" or self._pool is not None:
            return
        pool = ConnectionPool(
            conninfo=_connection_info(self.database_url),
            kwargs={"row_factory": dict_row},
            configure=_configure_connection,
            min_size=self.settings.min_size,
            max_size=self.settings.max_size,
            timeout=self.settings.wait_seconds,
            max_waiting=self.settings.max_waiting,
            open=False,
        )
        try:
            pool.open(wait=True, timeout=self.settings.wait_seconds)
        except PoolTimeout as exc:
            pool.close()
            raise DatabaseUnavailable("数据库连接池初始化超时") from exc
        except BaseException:
            pool.close()
            raise
        self._pool = pool

    def close(self) -> None:
        pool = self._pool
        self._pool = None
        if pool is not None:
            pool.close()

    @contextmanager
    def connect(self) -> Iterator[psycopg.Connection]:
        if self.settings.mode == "direct":
            with connect(self.database_url) as connection:
                yield connection
            return

        pool = self._pool
        if pool is None:
            raise DatabaseUnavailable("数据库连接池尚未启动")
        try:
            with pool.connection() as connection:
                yield connection
        except (PoolClosed, PoolTimeout, TooManyRequests) as exc:
            raise DatabaseUnavailable("数据库连接暂不可用") from exc

    def check_schema(self) -> None:
        with self.connect() as connection:
            _verify_schema(connection)

    def stats(self) -> dict[str, int]:
        pool = self._pool
        return pool.get_stats() if pool is not None else {}
