"""Store imported manual PDFs alongside the catalog records."""

import os

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "20261127_02"
down_revision = "20261127_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "manual_pdfs",
        sa.Column("manual_id", sa.String(80, collation="C"), nullable=False),
        sa.Column("sha256", sa.String(64, collation="C"), nullable=False),
        sa.Column("pdf", postgresql.BYTEA(), nullable=False),
        sa.Column("start_page", sa.Integer(), nullable=False),
        sa.Column("end_page", sa.Integer(), nullable=False),
        sa.Column("original_url", sa.String(2048), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("manual_id", name="pk_manual_pdfs"),
        sa.ForeignKeyConstraint(
            ["manual_id"],
            ["public.manuals.id"],
            name="fk_manual_pdfs_manual_id",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.UniqueConstraint("sha256", name="uq_manual_pdfs_sha256"),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_manual_pdfs_sha256_format"),
        sa.CheckConstraint("octet_length(pdf) BETWEEN 1 AND 26214400", name="ck_manual_pdfs_size"),
        sa.CheckConstraint(
            "start_page >= 1 AND end_page >= start_page AND end_page::bigint - start_page < 40",
            name="ck_manual_pdfs_page_range",
        ),
        schema="public",
    )

    role = os.environ.get("REPAIR_DATABASE_RUNTIME_ROLE")
    if role:
        grantee = op.get_bind().dialect.identifier_preparer.quote_identifier(role)
        op.execute(f"GRANT SELECT, INSERT ON TABLE public.manual_pdfs TO {grantee}")


def downgrade() -> None:
    op.drop_table("manual_pdfs", schema="public")
