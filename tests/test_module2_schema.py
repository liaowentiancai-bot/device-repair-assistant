from hashlib import sha256
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from psycopg import IntegrityError
from psycopg.errors import CheckViolation, ForeignKeyViolation, UniqueViolation

from database import check_schema, connect


ALEMBIC_CONFIG = Path(__file__).resolve().parents[1] / "alembic.ini"
STAGE1_REVISION = "20261127_01"
PDF = b"%PDF-1.7\nfixture\n%%EOF\n"
INSERT_PDF = """
    INSERT INTO manual_pdfs (manual_id, sha256, pdf, start_page, end_page)
    VALUES (%s, %s, %s, %s, %s)
"""


def _insert_manual(connection, manual_id):
    connection.execute(
        """INSERT INTO manuals (id, title, model, version, url, alarms, created_by_id, status)
           SELECT %s, 'Manual', 'ATV320', '1', 'https://example.com/manual.pdf', '[]', id, 'published'
           FROM users WHERE username = 'supervisor'""",
        (manual_id,),
    )


def test_module2_migrates_an_existing_module1_database(db_url, monkeypatch):
    monkeypatch.setenv("REPAIR_MIGRATION_DATABASE_URL", db_url)
    monkeypatch.delenv("REPAIR_DATABASE_RUNTIME_ROLE", raising=False)
    migration = Config(str(ALEMBIC_CONFIG))
    command.downgrade(migration, STAGE1_REVISION)

    with connect(db_url) as connection:
        _insert_manual(connection, "existing-manual")
        assert connection.execute("SELECT to_regclass('public.manual_pdfs') AS table_name").fetchone() == {
            "table_name": None,
        }
    with pytest.raises(RuntimeError, match="数据库结构版本"):
        check_schema(db_url)

    command.upgrade(migration, "head")

    check_schema(db_url)
    with connect(db_url) as connection:
        assert connection.execute("SELECT id, status FROM manuals WHERE id = 'existing-manual'").fetchone() == {
            "id": "existing-manual",
            "status": "published",
        }
        assert connection.execute("SELECT count(*) AS count FROM manual_pdfs").fetchone() == {"count": 0}


def test_manual_pdf_owns_one_hash_and_references_one_catalog_manual(db_url):
    digest = sha256(PDF).hexdigest()
    with connect(db_url) as connection:
        _insert_manual(connection, "pdf-manual")
        _insert_manual(connection, "another-manual")
        connection.execute(INSERT_PDF, ("pdf-manual", digest, PDF, 1, 40))

        with pytest.raises(UniqueViolation) as duplicate, connection.transaction():
            connection.execute(INSERT_PDF, ("another-manual", digest, PDF, 1, 1))
        assert duplicate.value.diag.constraint_name == "uq_manual_pdfs_sha256"

        with pytest.raises(UniqueViolation) as duplicate, connection.transaction():
            connection.execute(INSERT_PDF, ("pdf-manual", "2" * 64, PDF, 1, 1))
        assert duplicate.value.diag.constraint_name == "pk_manual_pdfs"

        with pytest.raises(ForeignKeyViolation) as orphan, connection.transaction():
            connection.execute(INSERT_PDF, ("missing-manual", "3" * 64, PDF, 1, 1))
        assert orphan.value.diag.constraint_name == "fk_manual_pdfs_manual_id"

        with pytest.raises(IntegrityError) as restricted, connection.transaction():
            connection.execute("DELETE FROM manuals WHERE id = 'pdf-manual'")
        assert restricted.value.diag.constraint_name == "fk_manual_pdfs_manual_id"
        assert connection.execute("SELECT pdf FROM manual_pdfs WHERE manual_id = 'pdf-manual'").fetchone() == {
            "pdf": PDF,
        }


def test_manual_pdf_rejects_invalid_digest_size_and_page_ranges(db_url):
    digest = sha256(PDF).hexdigest()
    with connect(db_url) as connection:
        _insert_manual(connection, "pdf-manual")
        invalid_inputs = [
            (digest.upper(), PDF, 1, 1, "ck_manual_pdfs_sha256_format"),
            (digest, b"", 1, 1, "ck_manual_pdfs_size"),
            (digest, PDF, 0, 1, "ck_manual_pdfs_page_range"),
            (digest, PDF, 2, 1, "ck_manual_pdfs_page_range"),
            (digest, PDF, 1, 41, "ck_manual_pdfs_page_range"),
        ]
        for invalid_digest, pdf, first, last, constraint in invalid_inputs:
            with pytest.raises(CheckViolation) as invalid, connection.transaction():
                connection.execute(INSERT_PDF, ("pdf-manual", invalid_digest, pdf, first, last))
            assert invalid.value.diag.constraint_name == constraint

        with pytest.raises(CheckViolation) as too_large, connection.transaction():
            connection.execute(
                """INSERT INTO manual_pdfs (manual_id, sha256, pdf, start_page, end_page)
                   VALUES ('pdf-manual', %s, decode(repeat('00', 26214401), 'hex'), 1, 1)""",
                (digest,),
            )
        assert too_large.value.diag.constraint_name == "ck_manual_pdfs_size"


def test_manual_accepts_only_its_own_canonical_internal_pdf_url(db_url):
    manual_id = "pdf-manual"
    with connect(db_url) as connection:
        _insert_manual(connection, manual_id)
        update_url = "UPDATE manuals SET url = %s WHERE id = %s RETURNING url"
        for bad_url in (
            "/another-path",
            "/api/v1/manuals/another-manual/pdf",
            f"/api/v1/manuals/{manual_id}/pdf#page=1",
            "https://user@example.com/manual.pdf",
        ):
            with pytest.raises(CheckViolation) as invalid, connection.transaction():
                connection.execute(update_url, (bad_url, manual_id))
            assert invalid.value.diag.constraint_name == "ck_manuals_source_url"

        pdf_url = f"/api/v1/manuals/{manual_id}/pdf"
        assert connection.execute(update_url, (pdf_url, manual_id)).fetchone() == {"url": pdf_url}
