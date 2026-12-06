"""Persist manual-scoped vector indexes with leased, atomic publication."""

import logging
import math
from array import array
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from time import monotonic, sleep
from typing import ContextManager, Protocol
from uuid import UUID, uuid4

from psycopg import Connection, Error, errors, sql


logger = logging.getLogger(__name__)
_KEY_WHERE = "manual_id = %(manual_id)s AND model = %(model)s AND document_hash = %(document_hash)s"
_ARRAY_SCORE = sql.SQL("""
    (SELECT sum(left_value::double precision * right_value::double precision)
     FROM unnest(entry.embedding, %(query)s::real[]) AS pair(left_value, right_value))
""")
_RANK = sql.SQL("""
    WITH scored AS MATERIALIZED (
        SELECT alarm_code, {score} AS similarity
        FROM public.manual_vectors AS entry
        WHERE {key_where} AND cardinality(embedding) = %(dimensions)s
    )
    SELECT alarm_code FROM scored
    WHERE similarity >= %(min_similarity)s
    ORDER BY similarity DESC, alarm_code COLLATE "C" ASC LIMIT %(limit)s
""")
_OPTIONAL_OPERATOR_ERRORS = (
    errors.UndefinedFunction, errors.UndefinedObject, errors.InvalidSchemaName, errors.InsufficientPrivilege,
)


class VectorStoreUnavailable(Exception):
    pass


@dataclass(frozen=True)
class VectorIndexKey:
    manual_id: str
    model: str
    document_hash: bytes

    def parameters(self) -> dict:
        return {"manual_id": self.manual_id, "model": self.model, "document_hash": self.document_hash}


class VectorStore(Protocol):
    def ensure_index(
        self, key: VectorIndexKey, codes: list[str], build: Callable[[], Sequence[array]],
    ) -> None: ...

    def search(
        self, key: VectorIndexKey, query_vector: array, *, min_similarity: float, limit: int,
    ) -> list[str]: ...


class PostgresVectorStore:
    def __init__(
        self, connect: Callable[[], ContextManager[Connection]], *, use_pgvector: bool = True,
        lease_seconds: float = 60, wait_seconds: float = 30,
    ):
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("vector index lease_seconds must be positive")
        if not math.isfinite(wait_seconds) or wait_seconds < 0:
            raise ValueError("vector index wait_seconds must be nonnegative")
        self._connect = connect
        self.use_pgvector = use_pgvector
        self.lease_seconds = lease_seconds
        self.wait_seconds = wait_seconds

    def ensure_index(
        self, key: VectorIndexKey, codes: list[str], build: Callable[[], Sequence[array]],
    ) -> None:
        if not 1 <= len(codes) <= 500 or len(set(codes)) != len(codes):
            raise VectorStoreUnavailable("invalid vector index catalog")
        try:
            token = self._wait_or_claim(key, len(codes))
            if token is None:
                return
            try:
                # Keep model work outside all database transactions and pool checkouts.
                vectors = build()
                self._publish(key, token, codes, vectors)
            except Exception:
                try:
                    self._expire_lease(key, token)
                except Error:
                    logger.warning("Could not release manual vector index lease after build failure")
                raise
        except Error as error:
            raise VectorStoreUnavailable("manual vector index storage unavailable") from error

    def _wait_or_claim(self, key: VectorIndexKey, entry_count: int) -> UUID | None:
        token = uuid4()
        deadline = monotonic() + self.wait_seconds
        params = {**key.parameters(), "entry_count": entry_count, "token": token, "lease": self.lease_seconds}
        while True:
            with self._connect() as conn:
                current = conn.execute(
                    f"""SELECT entry_count, dimensions, lease_until <= clock_timestamp() AS expired
                        FROM public.manual_vector_indexes WHERE {_KEY_WHERE}""",
                    params,
                ).fetchone()
                if current is not None:
                    if current["entry_count"] != entry_count:
                        raise VectorStoreUnavailable("stored manual vector entry count differs")
                    if current["dimensions"] is not None:
                        return None
                if current is None or current["expired"]:
                    claimed = conn.execute(
                        """
                        INSERT INTO public.manual_vector_indexes AS current (
                            manual_id, model, document_hash, entry_count, build_token, lease_until
                        ) VALUES (
                            %(manual_id)s, %(model)s, %(document_hash)s, %(entry_count)s, %(token)s,
                            clock_timestamp() + (%(lease)s * interval '1 second')
                        )
                        ON CONFLICT (manual_id, model, document_hash) DO UPDATE
                        SET build_token = EXCLUDED.build_token, lease_until = EXCLUDED.lease_until,
                            updated_at = clock_timestamp()
                        WHERE current.dimensions IS NULL AND current.lease_until <= clock_timestamp()
                          AND current.entry_count = EXCLUDED.entry_count
                        RETURNING build_token
                        """,
                        params,
                    ).fetchone()
                    if claimed is not None:
                        return token
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise VectorStoreUnavailable("manual vector index build is still in progress")
            sleep(min(remaining, 0.15))

    def _expire_lease(self, key: VectorIndexKey, token: UUID) -> None:
        with self._connect() as conn:
            conn.execute(
                f"""UPDATE public.manual_vector_indexes
                    SET lease_until = clock_timestamp(), updated_at = clock_timestamp()
                    WHERE {_KEY_WHERE} AND build_token = %(token)s""",
                {**key.parameters(), "token": token},
            )

    def _publish(self, key: VectorIndexKey, token: UUID, codes: list[str], vectors: Sequence[array]) -> None:
        dimensions = len(vectors[0]) if vectors else 0
        if len(vectors) != len(codes) or not 1 <= dimensions <= 4096 or any(
            len(vector) != dimensions or not any(vector) or any(not -1 <= value <= 1 for value in vector)
            for vector in vectors
        ):
            raise VectorStoreUnavailable("model returned unpublishable manual vectors")
        params = {**key.parameters(), "token": token, "dimensions": dimensions}
        with self._connect() as conn:
            current = conn.execute(
                f"""SELECT entry_count FROM public.manual_vector_indexes
                    WHERE {_KEY_WHERE} AND build_token = %(token)s FOR UPDATE""",
                params,
            ).fetchone()
            if current is None or current["entry_count"] != len(codes):
                raise VectorStoreUnavailable("manual vector index build lease was superseded")
            with conn.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO public.manual_vectors (manual_id, model, document_hash, alarm_code, embedding)
                    VALUES (%s, %s, %s, %s, %s::real[])
                    """,
                    (
                        (key.manual_id, key.model, key.document_hash, code, vector.tolist())
                        for code, vector in zip(codes, vectors, strict=True)
                    ),
                )
            conn.execute(
                f"""UPDATE public.manual_vector_indexes
                    SET dimensions = %(dimensions)s, build_token = NULL, lease_until = NULL,
                        updated_at = clock_timestamp()
                    WHERE {_KEY_WHERE} AND build_token = %(token)s""",
                params,
            )

    def search(
        self, key: VectorIndexKey, query_vector: array, *, min_similarity: float, limit: int,
    ) -> list[str]:
        params = {
            **key.parameters(), "query": query_vector.tolist(), "dimensions": len(query_vector),
            "min_similarity": min_similarity, "limit": limit,
        }
        try:
            with self._connect() as conn:
                index = conn.execute(
                    f"SELECT dimensions FROM public.manual_vector_indexes WHERE {_KEY_WHERE}", params,
                ).fetchone()
                if index is None or index["dimensions"] != len(query_vector):
                    raise VectorStoreUnavailable("stored document and query embedding dimensions differ")
                namespace = self._extension_schema(conn) if self.use_pgvector else None
                if namespace is not None:
                    try:
                        with conn.transaction():
                            score = sql.SQL(
                                "-(entry.embedding::{schema}.vector "
                                "OPERATOR({schema}.<#>) (%(query)s::real[])::{schema}.vector)"
                            ).format(schema=sql.Identifier(namespace))
                            return self._rank(conn, score, params)
                    except _OPTIONAL_OPERATOR_ERRORS:
                        logger.warning("Optional pgvector operator unavailable; using portable exact rank")
                return self._rank(conn, _ARRAY_SCORE, params)
        except Error as error:
            raise VectorStoreUnavailable("manual vector search storage unavailable") from error

    @staticmethod
    def _extension_schema(conn: Connection) -> str | None:
        row = conn.execute(
            """SELECT namespace.nspname FROM pg_extension AS extension
               JOIN pg_namespace AS namespace ON namespace.oid = extension.extnamespace
               WHERE extension.extname = 'vector' AND has_schema_privilege(namespace.oid, 'USAGE')""",
        ).fetchone()
        return row["nspname"] if row is not None else None

    @staticmethod
    def _rank(conn: Connection, score: sql.Composable, params: dict) -> list[str]:
        statement = _RANK.format(key_where=sql.SQL(_KEY_WHERE), score=score)
        return [row["alarm_code"] for row in conn.execute(statement, params).fetchall()]
