import os

from alembic import context
from sqlalchemy import create_engine, pool

from database import sqlalchemy_url


config = context.config
database_url = (
    os.environ.get("REPAIR_MIGRATION_DATABASE_URL")
    or os.environ.get("REPAIR_DATABASE_URL")
    or config.get_main_option("sqlalchemy.url")
)
if not database_url:
    raise RuntimeError("请设置 REPAIR_MIGRATION_DATABASE_URL 或 REPAIR_DATABASE_URL")
url = sqlalchemy_url(database_url)


if context.is_offline_mode():
    context.configure(
        url=url, literal_binds=True, dialect_opts={"paramstyle": "named"},
        version_table_schema="public",
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, version_table_schema="public")
        with context.begin_transaction():
            context.run_migrations()
