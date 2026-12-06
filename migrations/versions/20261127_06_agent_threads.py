"""Add private conversation history and durable human draft approvals."""

import os

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "20261127_06"
down_revision = "20261127_05"
branch_labels = None
depends_on = None


def _reference(columns, target, name):
    return sa.ForeignKeyConstraint(columns, target, name=name, ondelete="RESTRICT", onupdate="RESTRICT")


def _time(name):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def upgrade() -> None:
    op.create_table(
        "agent_threads",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("manual_id", sa.String(80, collation="C"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="0"),
        _time("created_at"),
        _time("updated_at"),
        sa.PrimaryKeyConstraint("id", name="pk_agent_threads"),
        _reference(["actor_id"], ["public.users.id"], "fk_agent_threads_actor"),
        _reference(["manual_id"], ["public.manuals.id"], "fk_agent_threads_manual"),
        sa.CheckConstraint("version >= 0", name="ck_agent_threads_version"),
        schema="public",
    )
    op.create_index(
        "ix_agent_threads_actor_recent", "agent_threads",
        ["actor_id", sa.text("updated_at DESC"), sa.text("id DESC")], schema="public",
    )
    op.create_index("ix_agent_threads_manual", "agent_threads", ["manual_id"], schema="public")

    op.create_table(
        "agent_thread_turns",
        sa.Column("thread_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("user_query", sa.String(1000), nullable=False),
        sa.Column("result", postgresql.JSONB(), nullable=False),
        _time("created_at"),
        sa.PrimaryKeyConstraint("thread_id", "version", name="pk_agent_thread_turns"),
        _reference(["thread_id"], ["public.agent_threads.id"], "fk_agent_thread_turns_thread"),
        _reference(["run_id"], ["public.agent_runs.id"], "fk_agent_thread_turns_run"),
        sa.UniqueConstraint("run_id", name="uq_agent_thread_turns_run"),
        sa.CheckConstraint("version > 0", name="ck_agent_thread_turns_version"),
        sa.CheckConstraint("user_query ~ '[^[:space:]]'", name="ck_agent_thread_turns_query"),
        sa.CheckConstraint("jsonb_typeof(result) = 'object'", name="ck_agent_thread_turns_result"),
        schema="public",
    )

    op.create_table(
        "agent_thread_drafts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("thread_id", sa.Uuid(), nullable=False),
        sa.Column("turn_version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("draft", postgresql.JSONB(), nullable=False),
        sa.Column("work_order_id", sa.BigInteger(), nullable=True),
        _time("created_at"),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_agent_thread_drafts"),
        _reference(
            ["thread_id", "turn_version"],
            ["public.agent_thread_turns.thread_id", "public.agent_thread_turns.version"],
            "fk_agent_thread_drafts_turn",
        ),
        _reference(["work_order_id"], ["public.work_orders.id"], "fk_agent_thread_drafts_order"),
        sa.UniqueConstraint("thread_id", "turn_version", name="uq_agent_thread_drafts_turn"),
        sa.UniqueConstraint("work_order_id", name="uq_agent_thread_drafts_order"),
        sa.CheckConstraint(
            "status IN ('pending','confirmed','rejected') AND (status = 'pending') = (resolved_at IS NULL)"
            " AND (status = 'confirmed') = (work_order_id IS NOT NULL)",
            name="ck_agent_thread_drafts_resolution",
        ),
        sa.CheckConstraint("jsonb_typeof(draft) = 'object'", name="ck_agent_thread_drafts_payload"),
        schema="public",
    )
    op.create_index(
        "uq_agent_thread_drafts_pending", "agent_thread_drafts", ["thread_id"], unique=True,
        postgresql_where=sa.text("status = 'pending'"), schema="public",
    )

    role = os.environ.get("REPAIR_DATABASE_RUNTIME_ROLE")
    if role:
        grantee = op.get_bind().dialect.identifier_preparer.quote_identifier(role)
        op.execute(
            "GRANT SELECT, INSERT ON public.agent_threads, public.agent_thread_turns, public.agent_thread_drafts"
            f" TO {grantee}"
        )
        op.execute(f"GRANT UPDATE (version, updated_at) ON public.agent_threads TO {grantee}")
        op.execute(
            "GRANT UPDATE (status, work_order_id, resolved_at) ON public.agent_thread_drafts"
            f" TO {grantee}"
        )


def downgrade() -> None:
    for table in ("agent_thread_drafts", "agent_thread_turns", "agent_threads"):
        op.drop_table(table, schema="public")
