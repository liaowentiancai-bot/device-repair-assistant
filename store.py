import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path


class IdempotencyConflict(Exception):
    pass


class WorkOrderStore:
    def __init__(self, path: Path):
        self.path = path

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS work_orders (
                    id INTEGER PRIMARY KEY,
                    request_key TEXT UNIQUE,
                    manual_id TEXT NOT NULL,
                    alarm_code TEXT NOT NULL,
                    observation TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    source TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )"""
            )

    def save(self, payload: dict, source: dict, request_key: str | None) -> dict:
        with closing(self._connect()) as connection, connection:
            result = connection.execute(
                """INSERT INTO work_orders
                    (request_key, manual_id, alarm_code, observation, title, description, source, created_at)
                    VALUES (:request_key, :manual_id, :alarm_code, :observation, :title, :description,
                            :source, :created_at)
                    ON CONFLICT(request_key) DO NOTHING
                """,
                {
                    **payload,
                    "request_key": request_key,
                    "source": json.dumps(source, ensure_ascii=False),
                    "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
                },
            )
            if result.rowcount:
                row = connection.execute(
                    "SELECT * FROM work_orders WHERE id = ?", (result.lastrowid,)
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM work_orders WHERE request_key = ?", (request_key,)
                ).fetchone()
                if any(row[key] != value for key, value in payload.items()):
                    raise IdempotencyConflict
            return self._public_row(row)

    def list_orders(self) -> list[dict]:
        with closing(self._connect()) as connection:
            rows = connection.execute("SELECT * FROM work_orders ORDER BY id DESC").fetchall()
        return [self._public_row(row) for row in rows]

    @staticmethod
    def _public_row(row: sqlite3.Row) -> dict:
        result = dict(row)
        del result["request_key"]
        result["source"] = json.loads(result["source"])
        return result
