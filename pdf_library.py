from collections.abc import Mapping

from psycopg import Connection
from pydantic import TypeAdapter, ValidationError

from errors import ApiError
from ingest import PdfExtractionError, PdfTooLarge, extract_manual
from inventory import create_manual
from schemas import AlarmEntry, PdfImportInput


def import_pdf(
    connection: Connection, actor: Mapping, metadata: PdfImportInput, pdf: bytes, sha256: str,
) -> dict:
    try:
        entries = extract_manual(pdf, metadata.start_page, metadata.end_page)
        alarms = TypeAdapter(list[AlarmEntry]).validate_python(entries)
    except PdfTooLarge as error:
        raise ApiError(413, "pdf_too_large", str(error)) from error
    except PdfExtractionError as error:
        raise ApiError(422, "invalid_manual_pdf", str(error)) from error
    except ValidationError as error:
        raise ApiError(422, "invalid_manual_pdf", "提取的报警条目超过了可存储的格式限制。") from error

    manual = create_manual(
        connection, actor, {
            "id": metadata.manual_id,
            "title": metadata.title,
            "model": metadata.model,
            "version": metadata.version,
            "url": f"/api/v1/manuals/{metadata.manual_id}/pdf",
            "alarms": [entry.model_dump(mode="json") for entry in alarms],
        },
    )
    record = connection.execute(
        """
        INSERT INTO manual_pdfs (manual_id, pdf, sha256, start_page, end_page, original_url)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (sha256) DO NOTHING
        RETURNING manual_id
        """,
        (metadata.manual_id, pdf, sha256, metadata.start_page, metadata.end_page, metadata.original_url),
    ).fetchone()
    if record is None:
        raise ApiError(409, "duplicate_manual_pdf", "已导入过这份 PDF，请在手册管理中使用原登记。")

    return {
        "manual": manual,
        "entries": len(alarms),
        "sha256": sha256,
        "start_page": metadata.start_page,
        "end_page": metadata.end_page,
    }


def read_pdf(connection: Connection, actor: Mapping, manual_id: str) -> bytes:
    """Permit archived citations only through a current, visible work order."""
    row = connection.execute(
        """
        SELECT p.pdf
        FROM manual_pdfs AS p
        JOIN manuals AS m ON m.id = p.manual_id
        WHERE m.id = %(manual_id)s AND (
            %(role)s = 'supervisor' OR m.status = 'published' OR (
                m.status = 'archived' AND EXISTS (
                    SELECT 1 FROM work_orders AS w WHERE w.manual_id = m.id AND (
                        (%(role)s = 'employee' AND w.reporter_id = %(actor_id)s)
                        OR (%(role)s = 'technician' AND w.assignee_id = %(actor_id)s)
                    )
                )
            )
        )
        """,
        {"manual_id": manual_id, "role": actor["role"], "actor_id": actor["id"]},
    ).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "未找到可查看的 PDF 原件。")
    return bytes(row["pdf"])
