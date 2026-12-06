"""Bind assistant conversations to equipment and admit device-context trace steps."""

import sqlalchemy as sa
from alembic import op


revision = "20261127_07"
down_revision = "20261127_06"
branch_labels = None
depends_on = None

_STEPS = "ck_agent_runs_steps"
_DEVICE_FK = "fk_agent_threads_device"
_DEVICE_INDEX = "ix_agent_threads_device_actor_recent"


def _replace_steps_limit(max_steps: int) -> None:
    op.drop_constraint(_STEPS, "agent_runs", type_="check", schema="public")
    op.create_check_constraint(
        _STEPS, "agent_runs",
        f"jsonb_typeof(steps) = 'array' AND jsonb_array_length(steps) BETWEEN 1 AND {max_steps}",
        schema="public",
    )


def upgrade() -> None:
    op.add_column("agent_threads", sa.Column("device_id", sa.BigInteger(), nullable=True), schema="public")
    op.create_foreign_key(
        _DEVICE_FK, "agent_threads", "devices", ["device_id"], ["id"],
        source_schema="public", referent_schema="public", ondelete="RESTRICT", onupdate="RESTRICT",
    )
    op.create_index(
        _DEVICE_INDEX, "agent_threads", ["device_id", "actor_id", sa.text("updated_at DESC"), sa.text("id DESC")],
        postgresql_where=sa.text("device_id IS NOT NULL"), schema="public",
    )
    _replace_steps_limit(4)


def downgrade() -> None:
    op.execute("LOCK TABLE public.agent_threads, public.agent_runs IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.agent_threads WHERE device_id IS NOT NULL)
                OR EXISTS (SELECT 1 FROM public.agent_runs WHERE jsonb_array_length(steps) > 2)
                OR EXISTS (
                    SELECT 1 FROM public.agent_runs,
                        jsonb_array_elements(steps) AS step(value)
                    WHERE step.value->>'tool' NOT IN ('retrieve', 'answer_from_evidence', 'draft_from_alarm')
                )
            THEN
                RAISE EXCEPTION 'Cannot downgrade device threads: device bindings or newer agent traces exist';
            END IF;
        END $$
    """)
    _replace_steps_limit(2)
    op.drop_index(_DEVICE_INDEX, table_name="agent_threads", schema="public")
    op.drop_constraint(_DEVICE_FK, "agent_threads", type_="foreignkey", schema="public")
    op.drop_column("agent_threads", "device_id", schema="public")
