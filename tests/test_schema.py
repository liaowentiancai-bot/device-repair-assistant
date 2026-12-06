import json

import pytest
from psycopg import IntegrityError
from psycopg.errors import CheckViolation, UniqueViolation

from admin import AdminError, DEFAULT_MANUALS, create_user, import_manuals, update_user
from database import SCHEMA_REVISION, check_schema, connect


def test_alembic_stage1_schema_is_current(db_url):
    check_schema(db_url)
    with connect(db_url) as connection:
        row = connection.execute(
            """SELECT version_num, current_setting('transaction_isolation') AS isolation,
                      current_setting('lock_timeout') AS lock_timeout
               FROM public.alembic_version"""
        ).fetchone()
    assert row == {"version_num": SCHEMA_REVISION, "isolation": "read committed", "lock_timeout": "5s"}


def _ids(database_url):
    user_id = create_user(database_url, "schema_user", "Schema user", "employee", "test-fixture-password")
    with connect(database_url) as connection:
        device_id = connection.execute(
            """INSERT INTO devices (asset_code, name, model, location)
               VALUES ('SCHEMA_DEVICE', 'Schema device', 'ATV320', 'Test') RETURNING id"""
        ).fetchone()["id"]
    return int(user_id), device_id


def test_postgres_rejects_two_active_orders_and_preserves_history(db_url):
    user_id, device_id = _ids(db_url)
    insert_order = """INSERT INTO work_orders (device_id, reporter_id, title, observation, description)
                      VALUES (%s, %s, 'Test title', 'Test observation', 'Test description') RETURNING id"""
    with connect(db_url) as connection:
        first = connection.execute(insert_order, (device_id, user_id)).fetchone()["id"]
        with pytest.raises(UniqueViolation) as duplicate, connection.transaction():
            connection.execute(insert_order, (device_id, user_id))
        assert duplicate.value.diag.constraint_name == "uq_work_orders_active_device"

        connection.execute(
            "UPDATE work_orders SET status = 'cancelled', ended_at = now() WHERE id = %s", (first,),
        )
        second = connection.execute(insert_order, (device_id, user_id)).fetchone()["id"]
        assert second != first
        with pytest.raises(IntegrityError) as referenced, connection.transaction():
            connection.execute("DELETE FROM devices WHERE id = %s", (device_id,))
        assert referenced.value.diag.constraint_name == "fk_work_orders_device_id"


def test_postgres_validates_idempotency_response_shape(db_url):
    user_id, device_id = _ids(db_url)
    key = "schema_response_example"
    with connect(db_url) as connection:
        connection.execute(
            "INSERT INTO idempotency_records (actor_id, key, request_hash) VALUES (%s, %s, %s)",
            (user_id, key, bytes(32)),
        )
        with pytest.raises(CheckViolation) as invalid, connection.transaction():
            connection.execute(
                """UPDATE idempotency_records
                   SET response_status = 201, response_body = %s, device_id = %s
                   WHERE actor_id = %s AND key = %s""",
                (b"{}", device_id, user_id, key),
            )
        assert invalid.value.diag.constraint_name == "ck_idempotency_records_response_shape"
        connection.execute(
            """UPDATE idempotency_records
               SET response_status = 201, response_body = %s, device_id = %s, response_location = %s
               WHERE actor_id = %s AND key = %s""",
            (b"{}", device_id, f"/api/v1/devices/{device_id}", user_id, key),
        )


def test_manual_import_repeats_and_rolls_back_on_conflict(db_url, tmp_path):
    username = "schema_supervisor"
    create_user(db_url, username.upper(), "Schema supervisor", "supervisor", "test-fixture-password")
    records = json.loads(DEFAULT_MANUALS.read_text(encoding="utf-8"))
    assert import_manuals(db_url, username, DEFAULT_MANUALS) == (len(records), 0, 0)
    assert import_manuals(db_url, username, DEFAULT_MANUALS) == (0, 0, len(records))

    source = tmp_path / "conflicting-manuals.json"
    new_manual = {**records[0], "id": "a-new-manual"}
    conflicting_manual = {**records[0], "title": "Conflicting title"}
    source.write_text(json.dumps([new_manual, conflicting_manual]), encoding="utf-8")
    with pytest.raises(AdminError, match=conflicting_manual["id"]):
        import_manuals(db_url, username, source)
    with connect(db_url) as connection:
        rows = connection.execute("SELECT id, status FROM manuals").fetchall()
    assert {row["id"]: row["status"] for row in rows} == {manual["id"]: "published" for manual in records}

    update_user(db_url, username, role=None, is_active=False)
    with pytest.raises(AdminError, match="启用的主管账号"):
        import_manuals(db_url, username, DEFAULT_MANUALS)
