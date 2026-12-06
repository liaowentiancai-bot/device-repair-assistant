"""Store privacy-preserving traces for controlled agent runs."""

import os

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "20261127_04"
down_revision = "20261127_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("manual_id", sa.String(80, collation="C"), nullable=False),
        sa.Column("intent", sa.String(16), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("requested_strategy", sa.String(8), nullable=False),
        sa.Column("effective_strategy", sa.String(8), nullable=False),
        sa.Column("elapsed_ms", sa.Integer(), nullable=False),
        sa.Column("steps", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_agent_runs"),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["public.users.id"], ondelete="RESTRICT", onupdate="RESTRICT",
            name="fk_agent_runs_actor",
        ),
        sa.ForeignKeyConstraint(
            ["manual_id"], ["public.manuals.id"], ondelete="RESTRICT", onupdate="RESTRICT",
            name="fk_agent_runs_manual",
        ),
        sa.CheckConstraint("intent IN ('lookup', 'answer', 'draft')", name="ck_agent_runs_intent"),
        sa.CheckConstraint(
            "status IN ('completed','clarify','insufficient','model_unavailable','needs_selection','step_limit')",
            name="ck_agent_runs_status",
        ),
        sa.CheckConstraint(
            "requested_strategy IN ('lexical','vector','hybrid')", name="ck_agent_runs_requested_strategy",
        ),
        sa.CheckConstraint(
            "effective_strategy IN ('lexical','vector','hybrid','exact','guard')",
            name="ck_agent_runs_effective_strategy",
        ),
        sa.CheckConstraint("elapsed_ms >= 0", name="ck_agent_runs_elapsed"),
        sa.CheckConstraint(
            "jsonb_typeof(steps) = 'array' AND jsonb_array_length(steps) BETWEEN 1 AND 2",
            name="ck_agent_runs_steps",
        ),
        schema="public",
    )
    op.create_index("ix_agent_runs_actor", "agent_runs", ["actor_id"], schema="public")
    op.create_index("ix_agent_runs_manual", "agent_runs", ["manual_id"], schema="public")
    role = os.environ.get("REPAIR_DATABASE_RUNTIME_ROLE")
    if role:
        quoted = op.get_bind().dialect.identifier_preparer.quote_identifier(role)
        op.execute(sa.text(f"GRANT SELECT, INSERT ON public.agent_runs TO {quoted}"))


def downgrade() -> None:
    op.drop_table("agent_runs", schema="public")
