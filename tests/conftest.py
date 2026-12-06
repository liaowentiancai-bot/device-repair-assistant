import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy.engine import make_url

from app import create_app
from database import connect
from security import hash_password, issue_token


ROOT = Path(__file__).resolve().parents[1]
TEST_SECRET = "stage1-pytest-signing-key-not-for-deployment"
TEST_PASSWORD = "stage1-pytest-login-password"
USERS = [
    ("employee", "报修员工", "employee"),
    ("employee2", "其他员工", "employee"),
    ("tech", "维修员一", "technician"),
    ("tech2", "维修员二", "technician"),
    ("supervisor", "值班主管", "supervisor"),
]


@pytest.fixture(scope="session")
def test_password_hash():
    return hash_password(TEST_PASSWORD)


@pytest.fixture
def db_url(monkeypatch, test_password_hash):
    admin_url = os.environ.get("REPAIR_TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("set REPAIR_TEST_DATABASE_URL to run the PostgreSQL integration suite")
    db_name = "repair_pytest_" + uuid4().hex
    db_identifier = sql.Identifier(db_name)
    test_url = make_url(admin_url).set(database=db_name).render_as_string(hide_password=False)

    with connect(admin_url) as admin_conn:
        admin_conn.autocommit = True
        admin_conn.execute(sql.SQL("CREATE DATABASE {}").format(db_identifier))
        try:
            with monkeypatch.context() as patch:
                patch.setenv("REPAIR_MIGRATION_DATABASE_URL", test_url)
                patch.delenv("REPAIR_DATABASE_RUNTIME_ROLE", raising=False)
                command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
            with connect(test_url) as connection:
                with connection.cursor() as cursor:
                    cursor.executemany(
                        "INSERT INTO users (username, display_name, role, password_hash) VALUES (%s, %s, %s, %s)",
                        [(*user, test_password_hash) for user in USERS],
                    )
            yield test_url
        finally:
            admin_conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(db_identifier))


@pytest.fixture
def client(db_url):
    with TestClient(create_app(database_url=db_url, jwt_secret=TEST_SECRET)) as test_client:
        yield test_client


@pytest.fixture
def headers(db_url):
    with connect(db_url) as connection:
        rows = connection.execute("SELECT id, username FROM users").fetchall()
    return {
        row["username"]: {"Authorization": f"Bearer {issue_token(row['id'], TEST_SECRET)['access_token']}"}
        for row in rows
    }


@pytest.fixture
def write_headers(headers):
    def build(username="supervisor", key=None):
        return {**headers[username], "Idempotency-Key": key if key is not None else uuid4().hex}

    return build
