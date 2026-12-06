"""Store shared, immutable manual vector indexes and atomic build leases."""

import os

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "20261127_05"
down_revision = "20261127_04"
branch_labels = None
depends_on = None

_KEY = ("manual_id", "model", "document_hash")


def _key_columns():
    return (
        sa.Column("manual_id", sa.String(80, collation="C"), nullable=False),
        sa.Column("model", sa.String(160, collation="C"), nullable=False),
        sa.Column("document_hash", postgresql.BYTEA(), nullable=False),
    )


def upgrade() -> None:
    op.create_table(
        "manual_vector_indexes",
        *_key_columns(),
        sa.Column("entry_count", sa.SmallInteger(), nullable=False),
        sa.Column("dimensions", sa.SmallInteger(), nullable=True),
        sa.Column("build_token", sa.Uuid(), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint(*_KEY, name="pk_manual_vector_indexes"),
        sa.ForeignKeyConstraint(
            ["manual_id"], ["public.manuals.id"], name="fk_manual_vector_indexes_manual",
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.CheckConstraint("octet_length(document_hash) = 32", name="ck_manual_vector_indexes_hash"),
        sa.CheckConstraint("char_length(model) > 0", name="ck_manual_vector_indexes_model"),
        sa.CheckConstraint("entry_count BETWEEN 1 AND 500", name="ck_manual_vector_indexes_entry_count"),
        sa.CheckConstraint(
            """(dimensions IS NULL AND build_token IS NOT NULL AND lease_until IS NOT NULL)
            OR (dimensions IS NOT NULL AND dimensions BETWEEN 1 AND 4096
                AND build_token IS NULL AND lease_until IS NULL)""",
            name="ck_manual_vector_indexes_state",
        ),
        schema="public",
    )
    op.create_table(
        "manual_vectors",
        *_key_columns(),
        sa.Column("alarm_code", sa.String(32, collation="C"), nullable=False),
        sa.Column("embedding", postgresql.ARRAY(sa.REAL()), nullable=False),
        sa.PrimaryKeyConstraint(*_KEY, "alarm_code", name="pk_manual_vectors"),
        sa.ForeignKeyConstraint(
            _KEY, [f"public.manual_vector_indexes.{field}" for field in _KEY],
            name="fk_manual_vectors_index", ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.CheckConstraint("char_length(alarm_code) > 0", name="ck_manual_vectors_alarm_code"),
        sa.CheckConstraint(
            """CASE WHEN array_ndims(embedding) = 1 THEN
                cardinality(embedding) BETWEEN 1 AND 4096 AND array_position(embedding, NULL) IS NULL
            ELSE false END""",
            name="ck_manual_vectors_embedding_shape",
        ),
        schema="public",
    )
    role = os.environ.get("REPAIR_DATABASE_RUNTIME_ROLE")
    if role:
        grantee = op.get_bind().dialect.identifier_preparer.quote_identifier(role)
        op.execute(f"GRANT SELECT, INSERT ON public.manual_vector_indexes, public.manual_vectors TO {grantee}")
        op.execute(
            "GRANT UPDATE (dimensions, build_token, lease_until, updated_at)"
            f" ON public.manual_vector_indexes TO {grantee}"
        )


def downgrade() -> None:
    op.drop_table("manual_vectors", schema="public")
    op.drop_table("manual_vector_indexes", schema="public")
