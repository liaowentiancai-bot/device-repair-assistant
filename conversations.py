"""Private conversation history and explicit, transactional repair-order approval."""

import re
import unicodedata
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, StrictBool, model_validator

import agent_runtime
import idempotency
import inventory
import orders
from answering import source_spans
from errors import ApiError
from hybrid import Strategy
from schemas import Draft, Id, Input, ManualId, OrderCreate, Text1000, WorkOrder, normalize_label


HISTORY_LIMIT = 8
THREAD_LIST_LIMIT = 20
_MAX_VERSION = 2**31 - 1
_THREAD_COLUMNS = "id, manual_id, device_id::text AS device_id, version, created_at, updated_at"
_DRAFT_COLUMNS = "id, turn_version, status, draft, work_order_id, created_at, resolved_at"
_CONFIRM_ROUTE = "/api/v1/agent/threads/{thread_id}/confirm"
_IMPLICIT_FOLLOWUP = re.compile(
    r"(?:那(?:么)?|所以|然后)?"
    r"(?:这(?:个|种)?(?:报警|故障|问题)?|它|那个|上面那个|刚才(?:那个)?)?"
    r"(?:该?怎么(?:办|处理|维修|解决|排查)|如何(?:处理|维修|解决|排查)|是什么意思|什么原因|原因是什么)"
    r"(?:吗|呢)?"
)
_ENGLISH_FOLLOWUPS = {"how do i fix it", "what should i do", "what should i do next", "what does it mean"}

Version = Annotated[int, Field(strict=True, ge=0, le=_MAX_VERSION)]


class ThreadCreate(Input):
    manual_id: ManualId | None = None
    device_id: Id | None = None

    @model_validator(mode="after")
    def require_manual_or_device(self):
        if self.manual_id is None and self.device_id is None:
            raise ValueError("请选择手册或设备。")
        return self


class TurnInput(Input):
    expected_version: Version
    query: Text1000
    intent: agent_runtime.Intent | Literal["auto"] = "auto"
    strategy: Strategy = "hybrid"
    max_steps: Annotated[int, Field(strict=True, ge=1, le=2)] = 2
    rerank: StrictBool | None = None

    @model_validator(mode="after")
    def validate_rerank_strategy(self):
        if self.rerank is True and self.strategy != "hybrid":
            raise ValueError("重排仅支持混合检索。")
        return self


class DraftReject(Input):
    expected_version: Version
    draft_id: UUID


class DraftConfirm(DraftReject):
    device_id: Id


class ThreadSummary(BaseModel):
    id: UUID
    manual_id: ManualId
    device_id: Id | None = None
    version: Version
    created_at: datetime
    updated_at: datetime


class ThreadTurn(BaseModel):
    version: Version
    user_query: Text1000
    result: agent_runtime.AgentOutput
    created_at: datetime


class ThreadDraft(BaseModel):
    id: UUID
    turn_version: Version
    status: Literal["pending", "confirmed", "rejected"]
    draft: Draft
    work_order_id: Id | None
    created_at: datetime
    resolved_at: datetime | None


class ThreadState(ThreadSummary):
    turns: list[ThreadTurn]
    pending_draft: ThreadDraft | None
    last_draft: ThreadDraft | None


class ConfirmResult(BaseModel):
    thread_id: UUID
    draft_id: UUID
    version: Version
    work_order: WorkOrder


def _owner_thread(conn: Connection, actor: dict, thread_id: UUID, *, lock=False) -> dict:
    suffix = " FOR UPDATE" if lock else ""
    row = conn.execute(
        f"SELECT {_THREAD_COLUMNS} FROM agent_threads WHERE id = %s AND actor_id = %s" + suffix,
        (thread_id, actor["id"]),
    ).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "未找到可查看的会话。")
    return row


def _published_manual(conn: Connection, manual_id: str) -> dict:
    manual = conn.execute(
        "SELECT * FROM manuals WHERE id = %s AND status = 'published' FOR SHARE",
        (manual_id,),
    ).fetchone()
    if manual is None:
        raise ApiError(404, "not_found", "未找到已发布的手册。")
    return manual


def _latest_manual_for_model(conn: Connection, model: str) -> str:
    # Normalize existing rows with the same Unicode rules as the write API.
    matching_ids = [
        row["id"] for row in conn.execute("SELECT id, model FROM manuals WHERE status = 'published'")
        if normalize_label(row["model"]) == model
    ]
    # A manual may have been archived since the candidate scan. Recheck under the row lock.
    manual = conn.execute(
        """SELECT id FROM manuals WHERE id = ANY(%s) AND status = 'published'
           ORDER BY updated_at DESC, id DESC LIMIT 1 FOR SHARE""",
        (matching_ids,),
    ).fetchone()
    if manual is None:
        raise ApiError(409, "missing_device_manual", "该设备型号暂无已发布的手册。")
    return manual["id"]


def _check_version(version: int, expected_version: int) -> None:
    if version != expected_version:
        raise ApiError(409, "version_conflict", "会话已有新进展，请重新读取后再操作。")
    if version == _MAX_VERSION:
        raise ApiError(409, "thread_version_limit", "会话已达到版本上限，请创建新会话。")


def _advance(conn: Connection, thread_id: UUID, expected_version: int) -> int:
    row = conn.execute(
        """UPDATE agent_threads SET version = version + 1, updated_at = clock_timestamp()
           WHERE id = %s AND version = %s RETURNING version""",
        (thread_id, expected_version),
    ).fetchone()
    if row is None:
        raise ApiError(409, "version_conflict", "会话已有新进展，请重新读取后再操作。")
    return row["version"]


def _draft_model(row: dict | None) -> ThreadDraft | None:
    if row is None:
        return None
    order_id = row["work_order_id"]
    return ThreadDraft.model_validate({**row, "work_order_id": str(order_id) if order_id is not None else None})


def _last_draft(conn: Connection, thread_id: UUID) -> ThreadDraft | None:
    row = conn.execute(
        f"""SELECT {_DRAFT_COLUMNS} FROM agent_thread_drafts
            WHERE thread_id = %s ORDER BY turn_version DESC LIMIT 1""",
        (thread_id,),
    ).fetchone()
    return _draft_model(row)


def _check_not_pending(draft: ThreadDraft | None) -> None:
    if draft is not None and draft.status == "pending":
        raise ApiError(409, "draft_pending", "请先明确确认或放弃待处理的工单草稿。")


def get_thread(conn: Connection, actor: dict, thread_id: UUID) -> ThreadState:
    row = _owner_thread(conn, actor, thread_id)
    turns = conn.execute(
        """SELECT version, user_query, result, created_at FROM agent_thread_turns
           WHERE thread_id = %s AND version <= %s ORDER BY version DESC LIMIT %s""",
        (thread_id, row["version"], HISTORY_LIMIT),
    ).fetchall()
    latest = _last_draft(conn, thread_id)
    return ThreadState.model_validate({
        **row, "turns": list(reversed(turns)), "last_draft": latest,
        "pending_draft": latest if latest is not None and latest.status == "pending" else None,
    })


def list_threads(
    conn: Connection, actor: dict, manual_id: str | None = None, device_id: str | None = None,
) -> list[ThreadSummary]:
    rows = conn.execute(
        f"""SELECT {_THREAD_COLUMNS} FROM agent_threads
            WHERE actor_id = %(actor_id)s
              AND (%(manual_id)s::text IS NULL OR manual_id = %(manual_id)s)
              AND (%(device_id)s::bigint IS NULL OR device_id = %(device_id)s)
              AND (%(manual_id)s IS NULL OR %(device_id)s IS NOT NULL OR device_id IS NULL)
            ORDER BY updated_at DESC, id DESC LIMIT %(limit)s""",
        {
            "actor_id": actor["id"], "manual_id": manual_id,
            "device_id": int(device_id) if device_id is not None else None, "limit": THREAD_LIST_LIMIT,
        },
    ).fetchall()
    return [ThreadSummary.model_validate(row) for row in rows]


def create_thread(
    conn: Connection, actor: dict, manual_id: str | None = None, device_id: str | None = None,
) -> ThreadState:
    device_key = int(device_id) if device_id is not None else None
    if device_key is None:
        if manual_id is None:
            raise ApiError(422, "validation_error", "请选择手册或设备。")
        _published_manual(conn, manual_id)
    else:
        device = conn.execute(
            "SELECT model FROM devices WHERE id = %s AND status <> 'retired' FOR SHARE",
            (device_key,),
        ).fetchone()
        if device is None:
            raise ApiError(404, "not_found", "未找到可用的设备。")
        device_model = normalize_label(device["model"])
        if manual_id is None:
            manual_id = _latest_manual_for_model(conn, device_model)
        elif normalize_label(_published_manual(conn, manual_id)["model"]) != device_model:
            raise ApiError(409, "device_manual_mismatch", "所选手册的型号与设备不匹配。")
    thread_id = uuid4()
    conn.execute(
        "INSERT INTO agent_threads (id, actor_id, manual_id, device_id) VALUES (%s, %s, %s, %s)",
        (thread_id, actor["id"], manual_id, device_key),
    )
    return get_thread(conn, actor, thread_id)


def _followup_alarm(thread: ThreadState, query: str) -> str | None:
    normalized = unicodedata.normalize("NFKC", query).strip()
    english = " ".join(normalized.strip(" .?!").casefold().split())
    chinese = re.sub(r"[\s？！?！.!。]", "", normalized)
    # Exact fits only: messages introducing a device, manual or new alarm code keep their own query.
    if not (_IMPLICIT_FOLLOWUP.fullmatch(chinese) or english in _ENGLISH_FOLLOWUPS) or not thread.turns:
        return None
    previous = thread.turns[-1].result
    if previous.trace.manual_id != thread.manual_id:
        return None
    if previous.retrieval.kind == "exact" and len(previous.retrieval.matches) == 1:
        return previous.retrieval.matches[0].code
    if previous.answer is not None and previous.answer.status == "answered" and len(previous.answer.sources) == 1:
        return previous.answer.sources[0].code
    return None


def prepare_turn(
    thread: ThreadState, data: TurnInput, *, intent: agent_runtime.Intent | None = None,
) -> agent_runtime.AgentInput:
    _check_version(thread.version, data.expected_version)
    _check_not_pending(thread.pending_draft)
    resolved = (intent or "answer") if data.intent == "auto" else data.intent
    anchor = _followup_alarm(thread, data.query) if resolved != "draft" else None
    query = f"{anchor}。{data.query}" if anchor else data.query
    operation = agent_runtime.AgentInput(
        manual_id=thread.manual_id, query=query, intent=resolved, strategy=data.strategy, max_steps=data.max_steps,
        rerank=data.rerank,
    )
    operation._contextual_answer = anchor is not None and resolved == "answer"
    return operation


def _grounded_quotes(output: agent_runtime.AgentOutput) -> bool:
    answer = output.answer
    if answer is None:
        return True
    if answer.status in {"exact", "answered"} and not answer.quotes:
        return False
    if answer.quotes and len(answer.quotes) != len(answer.sources):
        return False
    return all(
        bool(quote.splitlines())
        and set(quote.splitlines()) <= {line for span in source_spans(match) for line in span.splitlines()}
        for match, quote in zip(answer.sources, answer.quotes)
    )


def _validate_evidence(manual: dict, output: agent_runtime.AgentOutput) -> Draft | None:
    manual_id = manual["id"]
    catalog = inventory._catalog([manual])
    published = catalog.alarms[manual_id]
    matches = {match.code: match for match in output.retrieval.matches}
    sources = output.answer.sources if output.answer is not None else ()
    if (
        output.trace.manual_id != manual_id
        or len(matches) != len(output.retrieval.matches)
        or any(published.get(code) != match for code, match in matches.items())
        or any(matches.get(match.code) != match for match in sources)
        or not _grounded_quotes(output)
    ):
        raise ApiError(500, "invalid_agent_evidence", "助手给出的引用无法与当前手册核对。")
    if output.draft is None:
        return None
    draft = output.draft
    if (
        output.trace.intent != "draft" or output.retrieval.kind != "exact"
        or draft.manual_id != manual_id or len(matches) != 1 or draft.alarm_code not in matches
    ):
        raise ApiError(500, "invalid_agent_evidence", "助手给出的草稿无法与当前手册核对。")
    grounded = Draft.model_validate(inventory.draft_from_alarm(matches[draft.alarm_code], manual_id, draft.observation))
    if grounded != draft:
        raise ApiError(500, "invalid_agent_evidence", "助手给出的草稿无法与当前手册核对。")
    return grounded


def append_turn(
    conn: Connection, actor: dict, thread_id: UUID, expected_version: int, user_query: str,
    output: agent_runtime.AgentOutput,
) -> ThreadState:
    thread = _owner_thread(conn, actor, thread_id, lock=True)
    _check_version(thread["version"], expected_version)
    _check_not_pending(_last_draft(conn, thread_id))
    device_id = output.repair.device.id if output.repair is not None else None
    if device_id != thread["device_id"]:
        raise ApiError(500, "invalid_agent_evidence", "助手给出的设备与当前会话绑定不符。")
    manual = _published_manual(conn, thread["manual_id"])
    draft = _validate_evidence(manual, output)
    if draft is not None:
        orders.require_create(actor)
        output = output.model_copy(update={"draft": draft})
    # Access to an active work order can change after this turn is saved.
    recorded = output.model_dump(mode="json", exclude={"repair": {"active_order"}})
    version = _advance(conn, thread_id, expected_version)
    agent_runtime.store_trace(conn, actor["id"], output.trace)
    conn.execute(
        """INSERT INTO agent_thread_turns (thread_id, version, run_id, user_query, result)
           VALUES (%s, %s, %s, %s, %s)""",
        (thread_id, version, output.trace.run_id, user_query, Jsonb(recorded)),
    )
    if draft is not None:
        conn.execute(
            """INSERT INTO agent_thread_drafts (id, thread_id, turn_version, status, draft)
               VALUES (%s, %s, %s, 'pending', %s)""",
            (uuid4(), thread_id, version, Jsonb(draft.model_dump(mode="json"))),
        )
    return get_thread(conn, actor, thread_id)


def _require_pending(conn: Connection, thread_id: UUID, draft_id: UUID) -> dict:
    row = conn.execute(
        "SELECT draft, status FROM agent_thread_drafts WHERE thread_id = %s AND id = %s",
        (thread_id, draft_id),
    ).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "未找到可处理的草稿。")
    if row["status"] != "pending":
        raise ApiError(409, "draft_already_resolved", "该草稿已完成处理。")
    return row["draft"]


def _resolve(conn: Connection, draft_id: UUID, status: str, work_order_id: str | None = None) -> None:
    updated = conn.execute(
        """UPDATE agent_thread_drafts SET status = %s, work_order_id = %s, resolved_at = clock_timestamp()
           WHERE id = %s AND status = 'pending'""",
        (status, work_order_id, draft_id),
    )
    if updated.rowcount != 1:
        raise ApiError(409, "draft_already_resolved", "该草稿已完成处理。")


def reject_draft(conn: Connection, actor: dict, thread_id: UUID, draft_id: UUID, expected_version: int) -> ThreadState:
    thread = _owner_thread(conn, actor, thread_id, lock=True)
    _check_version(thread["version"], expected_version)
    _require_pending(conn, thread_id, draft_id)
    _resolve(conn, draft_id, "rejected")
    _advance(conn, thread_id, expected_version)
    return get_thread(conn, actor, thread_id)


def confirm_draft(
    conn: Connection, actor: dict, thread_id: UUID, draft_id: UUID, expected_version: int, device_id: str, key: str,
) -> idempotency.IdempotentResult:
    """Create the business order and confirm the pending draft in the caller's single transaction."""
    _owner_thread(conn, actor, thread_id)
    orders.require_create(actor)

    def write():
        thread = _owner_thread(conn, actor, thread_id, lock=True)
        if thread["device_id"] is not None and thread["device_id"] != device_id:
            raise ApiError(409, "thread_device_mismatch", "请为会话绑定的设备确认工单。")
        _check_version(thread["version"], expected_version)
        draft = _require_pending(conn, thread_id, draft_id)
        payload = OrderCreate(
            device_id=device_id, title=draft["title"], observation=draft["observation"],
            description=draft["description"], manual_id=draft["manual_id"], alarm_code=draft["alarm_code"],
        )
        order = WorkOrder.model_validate(orders.create_order(conn, actor, payload.model_dump()))
        _resolve(conn, draft_id, "confirmed", order.id)
        version = _advance(conn, thread_id, expected_version)
        response = ConfirmResult(thread_id=thread_id, draft_id=draft_id, version=version, work_order=order)
        return idempotency.WriteResult(
            201, response.model_dump(mode="json"), "work_order", order.id, f"/api/v1/work-orders/{order.id}",
        )

    def check_replay(kind, identifier):
        if kind != "work_order":
            raise ApiError(500, "internal_error", "服务内部错误。")
        orders.check_replay(conn, actor, identifier)

    return idempotency.execute(
        conn, actor_id=actor["id"], key=key, method="POST", route=_CONFIRM_ROUTE,
        path={"thread_id": str(thread_id)},
        body={"draft_id": str(draft_id), "expected_version": expected_version, "device_id": device_id},
        write=write, check_replay=check_replay,
    )
