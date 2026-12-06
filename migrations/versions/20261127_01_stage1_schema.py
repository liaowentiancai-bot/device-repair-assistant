"""Create the PostgreSQL schema for stage 1."""

import os

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "20261127_01"
down_revision = None
branch_labels = None
depends_on = None

USER_ROLES = "'employee', 'technician', 'supervisor'"
DEVICE_STATES = "'operational', 'fault_reported', 'under_maintenance', 'out_of_service', 'retired'"
MANUAL_STATES = "'draft', 'published', 'archived'"
ACTIVE_ORDER_STATES = "'submitted', 'assigned', 'in_progress', 'resolved'"
TERMINAL_ORDER_STATES = "'closed', 'cancelled'"
ORDER_STATES = f"{ACTIVE_ORDER_STATES}, {TERMINAL_ORDER_STATES}"
ORDER_ACTIONS = "'create', 'assign', 'reassign', 'start', 'resolve', 'reject_resolution', 'close', 'cancel'"
NOTE_REQUIRED_ACTIONS = "'reassign', 'resolve', 'reject_resolution', 'close', 'cancel'"


def identity_id() -> sa.Column:
    return sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False)


def created_at_column() -> sa.Column:
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def updated_at_column() -> sa.Column:
    return sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def foreign_key(table: str, column: str, target: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column],
        [f"public.{target}.id"],
        name=f"fk_{table}_{column}",
        ondelete="RESTRICT",
        onupdate="RESTRICT",
    )


def upgrade() -> None:
    op.create_table(
        "users",
        identity_id(),
        sa.Column("username", sa.String(64), nullable=False),
        sa.Column("display_name", sa.String(100), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        created_at_column(),
        updated_at_column(),
        sa.PrimaryKeyConstraint("id", name="pk_users"),
        sa.UniqueConstraint("username", name="uq_users_username"),
        sa.CheckConstraint("id > 0", name="ck_users_positive_id"),
        sa.CheckConstraint(
            """username COLLATE "C" ~ '^[a-z0-9][a-z0-9_.-]{2,63}$'""",
            name="ck_users_username_format",
        ),
        sa.CheckConstraint("display_name ~ '[^[:space:]]'", name="ck_users_display_name"),
        sa.CheckConstraint(f"role IN ({USER_ROLES})", name="ck_users_role"),
        schema="public",
    )
    op.create_index("ix_users_role_active_id", "users", ["role", "is_active", "id"], schema="public")

    op.create_table(
        "devices",
        identity_id(),
        sa.Column("asset_code", sa.String(64), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("model", sa.String(80), nullable=False),
        sa.Column("location", sa.String(120), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="operational"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        created_at_column(),
        updated_at_column(),
        sa.PrimaryKeyConstraint("id", name="pk_devices"),
        sa.UniqueConstraint("asset_code", name="uq_devices_asset_code"),
        sa.CheckConstraint("id > 0", name="ck_devices_positive_id"),
        sa.CheckConstraint(
            """asset_code COLLATE "C" ~ '^[A-Z0-9][A-Z0-9_-]{0,63}$'""",
            name="ck_devices_asset_code_format",
        ),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name="ck_devices_name"),
        sa.CheckConstraint("model ~ '[^[:space:]]'", name="ck_devices_model"),
        sa.CheckConstraint("location ~ '[^[:space:]]'", name="ck_devices_location"),
        sa.CheckConstraint(f"status IN ({DEVICE_STATES})", name="ck_devices_status"),
        sa.CheckConstraint("version >= 1", name="ck_devices_version"),
        schema="public",
    )
    op.create_index("ix_devices_status_id", "devices", ["status", sa.text("id DESC")], schema="public")
    op.create_index("ix_devices_model_id", "devices", ["model", sa.text("id DESC")], schema="public")

    op.create_table(
        "manuals",
        sa.Column("id", sa.String(80, collation="C"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("model", sa.String(80), nullable=False),
        sa.Column("version", sa.String(80), nullable=False),
        sa.Column("url", sa.String(2048), nullable=False),
        sa.Column("alarms", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("created_by_id", sa.BigInteger(), nullable=False),
        created_at_column(),
        updated_at_column(),
        sa.PrimaryKeyConstraint("id", name="pk_manuals"),
        foreign_key("manuals", "created_by_id", "users"),
        sa.CheckConstraint("id ~ '^[a-z0-9][a-z0-9_-]{0,79}$'", name="ck_manuals_id_format"),
        sa.CheckConstraint("title ~ '[^[:space:]]'", name="ck_manuals_title"),
        sa.CheckConstraint("model ~ '[^[:space:]]'", name="ck_manuals_model"),
        sa.CheckConstraint("version ~ '[^[:space:]]'", name="ck_manuals_version"),
        sa.CheckConstraint(
            "url ~* '^https://[^/?#@[:space:]]+([/?#]|$)'",
            name="ck_manuals_https_url",
        ),
        sa.CheckConstraint(
            "CASE WHEN jsonb_typeof(alarms) = 'array' THEN jsonb_array_length(alarms) <= 500 ELSE FALSE END",
            name="ck_manuals_alarms_array",
        ),
        sa.CheckConstraint(f"status IN ({MANUAL_STATES})", name="ck_manuals_status"),
        schema="public",
    )
    op.create_index("ix_manuals_model_status_id", "manuals", ["model", "status", "id"], schema="public")
    op.create_index("ix_manuals_status_id", "manuals", ["status", "id"], schema="public")
    op.create_index("ix_manuals_created_by_id", "manuals", ["created_by_id"], schema="public")

    op.create_table(
        "work_orders",
        identity_id(),
        sa.Column("device_id", sa.BigInteger(), nullable=False),
        sa.Column("reporter_id", sa.BigInteger(), nullable=False),
        sa.Column("assignee_id", sa.BigInteger(), nullable=True),
        sa.Column("manual_id", sa.String(80, collation="C"), nullable=True),
        sa.Column("alarm_code", sa.String(32), nullable=True),
        sa.Column("source_snapshot", postgresql.JSONB(), nullable=True),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("observation", sa.String(1000), nullable=False),
        sa.Column("description", sa.String(2000), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="submitted"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        created_at_column(),
        updated_at_column(),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_work_orders"),
        foreign_key("work_orders", "device_id", "devices"),
        foreign_key("work_orders", "reporter_id", "users"),
        foreign_key("work_orders", "assignee_id", "users"),
        foreign_key("work_orders", "manual_id", "manuals"),
        sa.CheckConstraint("id > 0", name="ck_work_orders_positive_id"),
        sa.CheckConstraint(
            """num_nonnulls(manual_id, alarm_code, source_snapshot) IN (0, 3)
            AND (source_snapshot IS NULL OR jsonb_typeof(source_snapshot) = 'object')
            AND (alarm_code IS NULL OR alarm_code ~ '[^[:space:]]')""",
            name="ck_work_orders_manual_reference",
        ),
        sa.CheckConstraint("title ~ '[^[:space:]]'", name="ck_work_orders_title"),
        sa.CheckConstraint("observation ~ '[^[:space:]]'", name="ck_work_orders_observation"),
        sa.CheckConstraint("description ~ '[^[:space:]]'", name="ck_work_orders_description"),
        sa.CheckConstraint(f"status IN ({ORDER_STATES})", name="ck_work_orders_status"),
        sa.CheckConstraint(
            """status = 'cancelled'
            OR (status = 'submitted' AND assignee_id IS NULL)
            OR (status IN ('assigned', 'in_progress', 'resolved', 'closed') AND assignee_id IS NOT NULL)""",
            name="ck_work_orders_assignee",
        ),
        sa.CheckConstraint("version >= 1", name="ck_work_orders_version"),
        sa.CheckConstraint(
            f"(ended_at IS NOT NULL) = (status IN ({TERMINAL_ORDER_STATES}))",
            name="ck_work_orders_ended_at",
        ),
        schema="public",
    )
    op.create_index(
        "uq_work_orders_active_device",
        "work_orders",
        ["device_id"],
        unique=True,
        postgresql_where=sa.text(f"status IN ({ACTIVE_ORDER_STATES})"),
        schema="public",
    )
    order_sort = [sa.text("created_at DESC"), sa.text("id DESC")]
    op.create_index("ix_work_orders_created_id", "work_orders", order_sort, schema="public")
    for field in ("reporter_id", "assignee_id", "device_id", "status"):
        op.create_index(f"ix_work_orders_{field}_created_id", "work_orders", [field, *order_sort], schema="public")
    op.create_index("ix_work_orders_manual_id", "work_orders", ["manual_id"], schema="public")

    op.create_table(
        "work_order_logs",
        identity_id(),
        sa.Column("work_order_id", sa.BigInteger(), nullable=False),
        sa.Column("order_version", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("from_status", sa.String(16), nullable=True),
        sa.Column("to_status", sa.String(16), nullable=False),
        sa.Column("from_assignee_id", sa.BigInteger(), nullable=True),
        sa.Column("to_assignee_id", sa.BigInteger(), nullable=True),
        sa.Column("note", sa.String(1000), nullable=True),
        created_at_column(),
        sa.PrimaryKeyConstraint("id", name="pk_work_order_logs"),
        sa.UniqueConstraint("work_order_id", "order_version", name="uq_work_order_logs_order_version"),
        foreign_key("work_order_logs", "work_order_id", "work_orders"),
        foreign_key("work_order_logs", "actor_id", "users"),
        foreign_key("work_order_logs", "from_assignee_id", "users"),
        foreign_key("work_order_logs", "to_assignee_id", "users"),
        sa.CheckConstraint("id > 0", name="ck_work_order_logs_positive_id"),
        sa.CheckConstraint(f"action IN ({ORDER_ACTIONS})", name="ck_work_order_logs_action"),
        sa.CheckConstraint(f"from_status IN ({ORDER_STATES})", name="ck_work_order_logs_from_status"),
        sa.CheckConstraint(f"to_status IN ({ORDER_STATES})", name="ck_work_order_logs_to_status"),
        sa.CheckConstraint(
            """(action = 'create' AND order_version = 1 AND from_status IS NULL AND to_status = 'submitted'
                AND from_assignee_id IS NULL AND to_assignee_id IS NULL)
            OR (action <> 'create' AND order_version >= 2 AND from_status IS NOT NULL)""",
            name="ck_work_order_logs_event_shape",
        ),
        sa.CheckConstraint(
            f"""(note IS NULL OR note ~ '[^[:space:]]')
            AND (action NOT IN ({NOTE_REQUIRED_ACTIONS}) OR note IS NOT NULL)""",
            name="ck_work_order_logs_note",
        ),
        schema="public",
    )
    for field in ("actor_id", "from_assignee_id", "to_assignee_id"):
        op.create_index(f"ix_work_order_logs_{field}", "work_order_logs", [field], schema="public")

    op.create_table(
        "idempotency_records",
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("key", sa.String(128, collation="C"), nullable=False),
        sa.Column("request_hash", postgresql.BYTEA(), nullable=False),
        sa.Column("response_status", sa.SmallInteger(), nullable=True),
        sa.Column("response_body", postgresql.BYTEA(), nullable=True),
        sa.Column("response_location", sa.String(256), nullable=True),
        sa.Column("work_order_id", sa.BigInteger(), nullable=True),
        sa.Column("device_id", sa.BigInteger(), nullable=True),
        sa.Column("manual_id", sa.String(80, collation="C"), nullable=True),
        created_at_column(),
        sa.PrimaryKeyConstraint("actor_id", "key", name="pk_idempotency_records"),
        foreign_key("idempotency_records", "actor_id", "users"),
        foreign_key("idempotency_records", "work_order_id", "work_orders"),
        foreign_key("idempotency_records", "device_id", "devices"),
        foreign_key("idempotency_records", "manual_id", "manuals"),
        sa.CheckConstraint("key ~ '^[A-Za-z0-9_-]{16,128}$'", name="ck_idempotency_records_key_format"),
        sa.CheckConstraint("octet_length(request_hash) = 32", name="ck_idempotency_records_fingerprint_length"),
        sa.CheckConstraint(
            """CASE WHEN response_status IS NULL THEN
                num_nonnulls(response_body, response_location, work_order_id, device_id, manual_id) = 0
            ELSE
                response_status IN (200, 201)
                AND response_body IS NOT NULL AND octet_length(response_body) > 0
                AND num_nonnulls(work_order_id, device_id, manual_id) = 1
                AND (response_location IS NOT NULL) = (response_status = 201)
            END""",
            name="ck_idempotency_records_response_shape",
        ),
        schema="public",
    )
    for field in ("work_order_id", "device_id", "manual_id"):
        op.create_index(f"ix_idempotency_records_{field}", "idempotency_records", [field], schema="public")

    grant_runtime_permissions()


def grant_runtime_permissions() -> None:
    role = os.environ.get("REPAIR_DATABASE_RUNTIME_ROLE")
    if not role:
        return

    grantee = op.get_bind().dialect.identifier_preparer.quote_identifier(role)
    op.execute(f"GRANT USAGE ON SCHEMA public TO {grantee}")
    op.execute(f"GRANT SELECT ON TABLE public.alembic_version, public.users TO {grantee}")
    # PostgreSQL requires UPDATE on one column for row-level SELECT FOR SHARE.
    op.execute(f"GRANT UPDATE (updated_at) ON TABLE public.users TO {grantee}")
    for table in ("devices", "manuals", "work_orders", "work_order_logs", "idempotency_records"):
        op.execute(f"GRANT SELECT, INSERT ON TABLE public.{table} TO {grantee}")

    op.execute(f"GRANT UPDATE (name, location, status, version, updated_at) ON TABLE public.devices TO {grantee}")
    op.execute(f"GRANT UPDATE (status, updated_at) ON TABLE public.manuals TO {grantee}")
    op.execute(
        f"GRANT UPDATE (assignee_id, status, version, updated_at, ended_at) ON TABLE public.work_orders TO {grantee}"
    )
    op.execute(
        "GRANT UPDATE (response_status, response_body, response_location, work_order_id, device_id, manual_id)"
        f" ON TABLE public.idempotency_records TO {grantee}"
    )
    op.execute(
        "GRANT USAGE ON SEQUENCE public.devices_id_seq, public.work_orders_id_seq, public.work_order_logs_id_seq"
        f" TO {grantee}"
    )


def downgrade() -> None:
    for table in ("idempotency_records", "work_order_logs", "work_orders", "manuals", "devices", "users"):
        op.drop_table(table, schema="public")
