import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from psycopg import Connection

from errors import ApiError


logger = logging.getLogger(__name__)
ResourceKind = Literal["work_order", "device", "manual"]


@dataclass(frozen=True)
class WriteResult:
    status: int
    payload: dict
    resource_kind: ResourceKind
    resource_id: int | str
    location: str | None = None


@dataclass(frozen=True)
class IdempotentResult:
    status: int
    body: bytes
    location: str | None
    replayed: bool = False


def _json_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def execute(
    conn: Connection,
    *,
    actor_id: int,
    key: str,
    method: str,
    route: str,
    path: dict,
    body: dict,
    write: Callable[[], WriteResult],
    check_replay: Callable[[ResourceKind, int | str], None],
) -> IdempotentResult:
    """Run inside the caller's write transaction after current actor authorization."""
    request_hash = hashlib.sha256(_json_bytes([method, route, path, body])).digest()
    claimed = conn.execute(
        """
        INSERT INTO idempotency_records (actor_id, key, request_hash)
        VALUES (%s, %s, %s)
        ON CONFLICT (actor_id, key) DO NOTHING
        RETURNING actor_id
        """,
        (actor_id, key, request_hash),
    ).fetchone()
    if claimed is None:
        # At READ COMMITTED, this separate statement sees the other transaction's commit.
        record = conn.execute(
            """
            SELECT request_hash, response_status, response_body, response_location,
                   work_order_id, device_id, manual_id
            FROM idempotency_records
            WHERE actor_id = %s AND key = %s
            """,
            (actor_id, key),
        ).fetchone()
        if record is None or record["response_status"] is None or record["response_body"] is None:
            logger.error("Incomplete committed idempotency record for actor_id=%s", actor_id)
            raise ApiError(500, "internal_error", "服务内部错误")
        if record["request_hash"] != request_hash:
            raise ApiError(409, "idempotency_key_conflict", "该幂等键已用于不同请求")

        resources = [
            (kind, record[f"{kind}_id"])
            for kind in ("work_order", "device", "manual")
            if record[f"{kind}_id"] is not None
        ]
        if len(resources) != 1:
            logger.error("Invalid idempotency resource for actor_id=%s", actor_id)
            raise ApiError(500, "internal_error", "服务内部错误")
        resource_kind, resource_id = resources[0]
        check_replay(resource_kind, resource_id)
        return IdempotentResult(
            record["response_status"],
            bytes(record["response_body"]),
            record["response_location"],
            replayed=True,
        )

    result = write()
    response_body = _json_bytes(result.payload)
    completed = conn.execute(
        """
        UPDATE idempotency_records
        SET response_status = %s,
            response_body = %s,
            response_location = %s,
            work_order_id = %s,
            device_id = %s,
            manual_id = %s
        WHERE actor_id = %s AND key = %s AND response_status IS NULL
        """,
        (
            result.status,
            response_body,
            result.location,
            int(result.resource_id) if result.resource_kind == "work_order" else None,
            int(result.resource_id) if result.resource_kind == "device" else None,
            result.resource_id if result.resource_kind == "manual" else None,
            actor_id,
            key,
        ),
    )
    if completed.rowcount != 1:
        logger.error("Idempotency claim could not be completed for actor_id=%s", actor_id)
        raise ApiError(500, "internal_error", "服务内部错误")
    return IdempotentResult(result.status, response_body, result.location)
