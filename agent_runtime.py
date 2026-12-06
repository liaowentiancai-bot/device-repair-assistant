import re
from collections.abc import Callable, Generator
from dataclasses import dataclass
from time import perf_counter
from typing import Annotated, Literal
from unicodedata import normalize
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, PrivateAttr, model_validator

from answering import Answer, AnswerModel, answer_fragments, answer_from_retrieval
from catalog import AlarmMatch, Catalog
from errors import ApiError
from hybrid import HybridRetriever, Strategy
from reranker import RerankTrace
from inventory import draft_from_alarm
from observability import Observability
from retrieval import Retrieval
from schemas import Device, Draft, Input, ManualId, OrderStatus, Text1000


Intent = Literal["lookup", "answer", "draft"]
RunStatus = Literal[
    "completed", "clarify", "insufficient", "model_unavailable", "needs_selection", "step_limit"
]
ResultKind = Literal["exact", "candidates", "clarify", "insufficient"]
EffectiveStrategy = Literal["exact", "guard", "lexical", "vector", "hybrid"]
Tool = Literal["resolve_device", "check_active_order", "retrieve", "answer_from_evidence", "draft_from_alarm"]
RepairAction = Literal["answer", "report", "status"]


_QUOTED = re.compile(r'“[^”]*”|「[^」]*」|『[^』]*』|《[^》]*》|"[^"]*"|`[^`]*`')
_THIS_DEVICE = r"(?:这台(?:设备|机台|机器|机)?|本机|当前机台)"
_OPEN_ORDER = r"(?:(?:在途|活动|活跃|未完成|未关闭)(?:的)?|正在处理的?|进行中的?)?(?:报修|维修)?(?:工单|报修单)"
_STATUS_ZH = re.compile(
    r"(?:工单|报修|维修|处理|设备|机台)的?(?:当前|目前|现在)?(?:是(?:什么)?)?(?:进展|进度|状态)"
    rf"|(?:是否有|有没有|有无|是不是有|还有|是否存在)(?:{_OPEN_ORDER}|人报修)"
    rf"|有{_OPEN_ORDER}(?:吗|么)"
    r"|(?:工单|报修单).{0,5}(?:到哪一步|处理到哪|处理完了吗|关闭了吗)"
    rf"|{_THIS_DEVICE}(?:现在)?(?:在维修吗|能用吗|能正常用吗)"
)
_STATUS_EN = frozenset({
    "check status", "check device status", "check repair status", "check work order status",
    "check the work order status", "what is the device status", "is this device available",
    "device status", "work order status", "what is the work order status", "what's the work order status",
    "is there an active work order", "does this device have an active work order",
})
_REPORT_EN = re.compile(
    r"(?:please )?(?:report (?:this |a )?fault|report this issue|file a repair ticket|submit a repair report"
    r"|(?:create|file|open) a (?:repair )?work order|draft a repair ticket|create a repair draft)"
    r"(?: for this (?:device|machine))?"
)
_REQUEST_PREFIX = r"(?:请(?:帮(?:我|忙)|你)?|麻烦(?:帮(?:我|忙)|你)?|帮我|帮忙|我要|我想|我需要|给我)"
_REPORT_CLAUSE = re.compile(
    rf"(?:(?:^|(?<=[,，。；;！!：:\n])|(?<=\s))\s*(?:现在|立即|立刻|先)?\s*{_REQUEST_PREFIX}?|{_REQUEST_PREFIX})\s*"
    rf"(?:(?:给|为){_THIS_DEVICE}\s*)?"
    r"(?:报修|(?:提交|创建|新建|生成|起草|开|发起|登记|提报|提|申请)\s*(?:一?[个张份条笔])?\s*"
    r"(?:报修|维修|故障)?(?:工单(?:草稿)?|报修单|报修申请|草稿|报修))"
    rf"{_THIS_DEVICE}?\s*(?:一下|吧|谢谢)?\s*(?=$|[,，。；;！!：:\n])"
)
_REPORT_IF_NO_ORDER = re.compile(
    rf"(?:(?:如果)?{_THIS_DEVICE}?\s*没有(?:{_OPEN_ORDER}|人报修)(?:的话)?"
    rf"|请?先?(?:查一下|查|看一下|看看){_THIS_DEVICE}?\s*(?:有没有|是否有)(?:{_OPEN_ORDER}|人报修)"
    r"\s*[,，]\s*没有(?:的话)?)"
    r"\s*[,，]?\s*(?:就|再)?请?\s*(?:帮我|帮忙)报修(?:一下|吧)?"
)
_UNCERTAIN_REPORT = re.compile(
    r"如果|假如|假设|要是|除非|万一|否则|的话|等.{0,10}(?:以后|之后|再报修)|先.{0,8}再报修"
    r"|[再才]\s*(?:请|帮(?:我|忙))|(?<!现在)(?<!马上)(?<!立刻)就\s*(?:请|帮(?:我|忙))"
    r"|\b(?:don['’]t|not|no|never|maybe|if|whether|cancel|skip|without|instead|how|should|can)\b"
    r"|[“”「」『』《》\"`]"
    r"|(?:不\s+|别|勿|不要|不用|不必|无需|不想|不需要|不希望|不可以|不能|先不|暂时?不|取消|停止|暂停|拒绝|"
    r"怎么|如何|是否|要不要|需不需要|该不该|应不应该|能不能|可不可以|建议|考虑|可能|只问|只查|"
    r"仅查询|示例|演示|测试)"
    r"[^,，。；;！!？?\n]{0,9}(?:报修|工单|草稿)"
)


def auto_repair_action(query: str) -> RepairAction:
    """Recognize explicit requests and use the read-only answer path for ambiguous wording."""
    if len(query) > 1000:
        return "answer"
    text = _QUOTED.sub(" ", normalize("NFKC", query).casefold()).strip()
    english = " ".join(text.split())
    if _REPORT_IF_NO_ORDER.fullmatch(text.rstrip(" .。!！")):
        return "report"
    if english.rstrip(" !.?") in _STATUS_EN or _STATUS_ZH.search(text):
        return "status"
    if _REPORT_EN.fullmatch(english.rstrip(" !.")):
        return "report"
    if not _UNCERTAIN_REPORT.search(text) and _REPORT_CLAUSE.search(text):
        return "report"
    return "answer"


class AgentQuery(Input):
    manual_id: ManualId
    query: Text1000
    strategy: Strategy = "hybrid"
    rerank: Annotated[bool, Field(strict=True)] | None = None

    @model_validator(mode="after")
    def validate_rerank(self):
        if self.rerank is True and self.strategy != "hybrid":
            raise ValueError("重排仅支持混合检索。")
        return self


class RetrieveInput(AgentQuery):
    top_k: Annotated[int, Field(strict=True, ge=1, le=10)] = 3


class RetrieveOutput(BaseModel):
    strategy: Strategy
    effective_strategy: EffectiveStrategy
    kind: ResultKind
    reason: str
    matches: list[AlarmMatch]
    fallback_reason: str | None
    rerank: RerankTrace | None = None


class AgentInput(AgentQuery):
    intent: Intent
    max_steps: Annotated[int, Field(strict=True, ge=1, le=2)] = 2
    _contextual_answer: bool = PrivateAttr(default=False)


class AgentStep(BaseModel):
    tool: Tool
    elapsed_ms: int


class RepairOrderLink(BaseModel):
    id: str
    status: OrderStatus


class RepairContextResult(BaseModel):
    device: Device
    active_order: RepairOrderLink | None = None
    availability: Literal["clear", "visible_order", "restricted_order", "device_unavailable"]
    action: RepairAction
    message: str


@dataclass(frozen=True)
class RepairContext:
    result: RepairContextResult
    steps: tuple[AgentStep, AgentStep]


class AgentTrace(BaseModel):
    run_id: UUID
    request_id: UUID
    manual_id: ManualId
    intent: Intent
    status: RunStatus
    requested_strategy: Strategy
    effective_strategy: EffectiveStrategy
    elapsed_ms: int
    steps: list[AgentStep]


class AgentOutput(BaseModel):
    trace: AgentTrace
    retrieval: RetrieveOutput
    answer: Answer | None = None
    draft: Draft | None = None
    repair: RepairContextResult | None = Field(default=None, exclude_if=lambda result: result is None)


def retrieve(
    retriever: HybridRetriever, catalog: Catalog, data: RetrieveInput, telemetry: Observability,
) -> RetrieveOutput:
    started = perf_counter()
    result = retriever.retrieve(
        catalog, data.manual_id, data.query, strategy=data.strategy, top_k=data.top_k, rerank=data.rerank,
    )
    telemetry.retrieval(data.strategy, result.effective_strategy, result.kind, started)
    return RetrieveOutput(
        strategy=data.strategy, effective_strategy=result.effective_strategy, kind=result.kind,
        reason=result.reason, matches=result.matches, fallback_reason=result.fallback_reason, rerank=result.rerank,
    )


def execute(
    data: AgentInput, catalog: Catalog, retriever: HybridRetriever, model: AnswerModel,
    request_id: UUID, telemetry: Observability, *, repair: RepairContext | None = None,
) -> AgentOutput:
    operation = execute_steps(data, catalog, retriever, model, request_id, telemetry, repair=repair)
    while True:
        try:
            next(operation)
        except StopIteration as finished:
            return finished.value


def execute_steps(
    data: AgentInput, catalog: Catalog, retriever: HybridRetriever, model: AnswerModel,
    request_id: UUID, telemetry: Observability, *,
    answer_stream: Callable[[Retrieval], Generator[str, None, Answer]] | None = None,
    repair: RepairContext | None = None,
) -> Generator[tuple[str, dict], None, AgentOutput]:
    started = perf_counter()
    steps: list[AgentStep] = []
    context_steps = repair.steps if repair is not None else ()
    context_result = repair.result if repair is not None else None
    intent = data.intent

    def step(tool: Tool, operation):
        begin = perf_counter()
        output = operation()
        steps.append(AgentStep(tool=tool, elapsed_ms=round((perf_counter() - begin) * 1000)))
        return output

    def finish(
        found: RetrieveOutput, status: RunStatus, answer: Answer | None = None, draft: Draft | None = None,
    ) -> AgentOutput:
        trace = AgentTrace(
            run_id=uuid4(), request_id=request_id, manual_id=data.manual_id, intent=data.intent, status=status,
            requested_strategy=data.strategy, effective_strategy=found.effective_strategy,
            elapsed_ms=round((perf_counter() - started) * 1000) + sum(step.elapsed_ms for step in context_steps),
            steps=[*context_steps, *steps],
        )
        return AgentOutput(trace=trace, retrieval=found, answer=answer, draft=draft, repair=context_result)

    if context_result is not None:
        yield "progress", {"phase": "checking_device"}
        action = context_result.action
        if action == "status" or (action == "report" and context_result.availability != "clear"):
            found = RetrieveOutput(
                strategy=data.strategy, effective_strategy="guard", kind="insufficient",
                reason=context_result.message, matches=[], fallback_reason=None,
            )
            yield "retrieval", found.model_dump(mode="json")
            return finish(found, "completed")
        intent = "draft" if action == "report" else "answer"

    yield "progress", {"phase": "retrieving"}
    search = RetrieveInput(manual_id=data.manual_id, query=data.query, strategy=data.strategy, rerank=data.rerank)
    found = step("retrieve", lambda: retrieve(retriever, catalog, search, telemetry))
    yield "retrieval", found.model_dump(mode="json")
    answer = None
    draft = None
    if not found.matches:
        status = "clarify" if found.kind == "clarify" else "insufficient"
    elif intent == "lookup":
        status = "completed"
    elif intent == "draft" and found.kind != "exact":
        status = "needs_selection"
    elif len(steps) == data.max_steps:
        status = "step_limit"
    elif intent == "draft":
        yield "progress", {"phase": "drafting"}
        draft = step("draft_from_alarm", lambda: draft_from_alarm(found.matches[0], data.manual_id, data.query))
        status = "completed"
    else:
        # The alarm stays exact for retrieval; a follow-up asks a new question about that entry.
        answer_kind = "candidates" if data._contextual_answer and found.kind == "exact" else found.kind
        search_result = Retrieval(answer_kind, found.matches, found.reason)
        if answer_kind != "exact":
            yield "progress", {"phase": "generating"}
        if answer_stream is None:
            answer = step(
                "answer_from_evidence",
                lambda: answer_from_retrieval(search_result, data.manual_id, data.query, model),
            )
        else:
            begin = perf_counter()
            answer = yield from answer_fragments(answer_stream(search_result))
            steps.append(AgentStep(tool="answer_from_evidence", elapsed_ms=round((perf_counter() - begin) * 1000)))
        status = "completed" if answer.status in {"exact", "answered"} else answer.status

    return finish(found, status, answer, draft)


def store_trace(connection: Connection, actor_id: int, trace: AgentTrace) -> None:
    connection.execute(
        """
        INSERT INTO agent_runs (
            id, request_id, actor_id, manual_id, intent, status, requested_strategy, effective_strategy,
            elapsed_ms, steps
        ) VALUES (
            %(run_id)s, %(request_id)s, %(actor_id)s, %(manual_id)s, %(intent)s, %(status)s,
            %(requested_strategy)s, %(effective_strategy)s, %(elapsed_ms)s, %(steps)s
        )
        """,
        {**trace.model_dump(), "actor_id": actor_id, "steps": Jsonb([step.model_dump() for step in trace.steps])},
    )


def get_trace(connection: Connection, actor, run_id: UUID) -> AgentTrace:
    row = connection.execute(
        """
        SELECT id AS run_id, request_id, manual_id, intent, status, requested_strategy,
               effective_strategy, elapsed_ms, steps
        FROM agent_runs WHERE id = %s AND (actor_id = %s OR %s)
        """,
        (run_id, actor["id"], actor["role"] == "supervisor"),
    ).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "未找到可查看的运行记录。")
    return AgentTrace.model_validate(row)
