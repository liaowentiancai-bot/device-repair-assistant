"""Allow the canonical same-origin URL for stored manual PDFs."""

from alembic import op


revision = "20261127_03"
down_revision = "20261127_02"
branch_labels = None
depends_on = None

EXTERNAL_HTTPS = "url ~* '^https://[^/?#@[:space:]]+([/?#]|$)'"
INTERNAL_PDF = "url = '/api/v1/manuals/' || id || '/pdf'"


def upgrade() -> None:
    op.drop_constraint("ck_manuals_https_url", "manuals", type_="check", schema="public")
    op.create_check_constraint(
        "ck_manuals_source_url",
        "manuals",
        f"{EXTERNAL_HTTPS} OR {INTERNAL_PDF}",
        schema="public",
    )


def downgrade() -> None:
    op.drop_constraint("ck_manuals_source_url", "manuals", type_="check", schema="public")
    op.create_check_constraint("ck_manuals_https_url", "manuals", EXTERNAL_HTTPS, schema="public")
