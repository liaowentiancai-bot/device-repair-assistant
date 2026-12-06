from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from agent_runtime import (
    AgentInput, AgentStep, RepairContext, RepairContextResult, RepairOrderLink, auto_repair_action, execute,
)
from answering import StreamCancellation
from catalog import Catalog
from hybrid import HybridRetriever
from observability import Observability
from schemas import Device
from streaming import agent_events


MANUAL = "atv320-v06"
DEVICE_STEPS = (
    AgentStep(tool="resolve_device", elapsed_ms=8),
    AgentStep(tool="check_active_order", elapsed_ms=9),
)


@pytest.mark.parametrize(("query", "expected"), [
    ("报修", "report"),
    ("我想报修这台设备", "report"),
    ("SCF5 一直响，帮我报修", "report"),
    ("这台机一启动就报 USF，帮我报修", "report"),
    ("显示USF请帮我生成一张报修工单草稿", "report"),
    ("停机了，麻烦提个维修工单", "report"),
    ("报告现象：设备缺相，请给这台设备报修。", "report"),
    ("Please file a repair ticket!", "report"),
    ("Create a work order for this machine.", "report"),
    ("没有活动工单的话帮我报修", "report"),
    ("查一下有没有工单，没有的话帮我报修", "report"),
    ("先查有没有人报修，没有的话帮我报修", "report"),
    ("现在有工单吗？", "status"),
    ("这台设备有没有正在处理的维修工单？", "status"),
    ("这台机有没有活动工单？", "status"),
    ("工单当前是什么状态？", "status"),
    ("查一下报修进度", "status"),
    ("先看有没有工单，再帮我报修", "status"),
    ("Does this device have an active work order?", "status"),
    ("USF 是什么，怎么处理？", "answer"),
    ("我有工单，USF 怎么处理？", "answer"),
    ("报修？", "answer"),
    ("这是不是需要报修？", "answer"),
    ("先别报修，只查手册", "answer"),
    ("别帮我报修，暂时不报修", "answer"),
    ("不 报修", "answer"),
    ("如果再次报警，就帮我报修", "answer"),
    ("再次报警就帮我报修", "answer"),
    ("机台不可用的话帮我报修", "answer"),
    ("没有的话帮我报修", "answer"),
    ("请解释「帮我报修」的意思", "answer"),
    ("演示：请帮我报修", "answer"),
    ("Don't file a work order.", "answer"),
    ("Please don't 报修", "answer"),
    ("Please don’t 报修", "answer"),
    ("Should I create a work order?", "answer"),
])
def test_auto_repair_action_matches_clear_requests_and_defaults_safely(query, expected):
    assert auto_repair_action(query) == expected


@pytest.fixture
def catalog():
    return Catalog.load(Path(__file__).resolve().parents[1] / "data" / "manuals.json")


class UnexpectedProvider:
    def retrieve(self, *args, **kwargs):
        pytest.fail("device guard reached retrieval")

    def ask(self, *args, **kwargs):
        pytest.fail("device guard reached the answer model")

    def stream(self, *args, **kwargs):
        pytest.fail("device guard reached model streaming")


def repair_context(action, availability):
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    status = {
        "clear": "operational", "visible_order": "fault_reported", "restricted_order": "fault_reported",
        "device_unavailable": "retired",
    }[availability]
    device = Device(
        id="17", asset_code="PRESS-17", name="压机", model="ATV320", location="厂区 A",
        status=status, version=4, created_at=now, updated_at=now,
    )
    active_order = RepairOrderLink(id="104", status="submitted") if availability == "visible_order" else None
    return RepairContext(
        result=RepairContextResult(
            device=device, active_order=active_order, availability=availability, action=action,
            message="已核对设备和在途工单。",
        ),
        steps=DEVICE_STEPS,
    )


@pytest.mark.parametrize(("action", "availability"), [
    ("status", "clear"),
    ("report", "visible_order"),
    ("report", "restricted_order"),
    ("report", "device_unavailable"),
])
def test_guard_stops_before_retrieval_or_model(catalog, action, availability):
    provider = UnexpectedProvider()
    context = repair_context(action, availability)
    data = AgentInput(manual_id=MANUAL, query="USF 报修", intent="draft" if action == "report" else "lookup")
    request_id = uuid4()
    output = execute(data, catalog, provider, provider, request_id, Observability(), repair=context)
    assert output.trace.status == "completed"
    assert output.trace.intent == data.intent
    assert output.trace.request_id == request_id
    assert output.trace.steps == list(DEVICE_STEPS)
    assert output.trace.elapsed_ms >= 17
    assert output.retrieval.effective_strategy == "guard" and output.retrieval.matches == []
    assert output.retrieval.reason == context.result.message and output.retrieval.fallback_reason is None
    assert output.repair == context.result and output.answer is None and output.draft is None


@pytest.mark.parametrize(("max_steps", "status", "rag_tools"), [
    (1, "step_limit", ["retrieve"]),
    (2, "completed", ["retrieve", "draft_from_alarm"]),
])
def test_device_context_does_not_consume_rag_step_budget(catalog, max_steps, status, rag_tools):
    data = AgentInput(manual_id=MANUAL, query="USF，帮我报修", intent="draft", max_steps=max_steps)
    retriever = HybridRetriever()
    result = execute(
        data, catalog, retriever, UnexpectedProvider(), uuid4(), Observability(),
        repair=repair_context("report", "clear"),
    )
    assert result.trace.status == status
    assert [step.tool for step in result.trace.steps] == ["resolve_device", "check_active_order", *rag_tools]
    assert result.retrieval.effective_strategy == "exact"
    if max_steps == 2:
        assert result.draft.alarm_code == "USF"
    else:
        assert result.draft is None

    legacy = execute(data, catalog, retriever, UnexpectedProvider(), uuid4(), Observability())
    assert "repair" not in legacy.model_dump(mode="json")
    assert [step.tool for step in legacy.trace.steps] == rag_tools
    assert legacy.trace.status == status and legacy.draft == result.draft


def test_answer_remains_available_with_an_existing_order(catalog):
    data = AgentInput(manual_id=MANUAL, query="USF 是什么？", intent="answer")
    result = execute(
        data, catalog, HybridRetriever(), UnexpectedProvider(), uuid4(), Observability(),
        repair=repair_context("answer", "visible_order"),
    )
    assert result.trace.status == "completed" and result.answer.status == "exact"
    assert result.repair.active_order.id == "104" and result.draft is None
    assert [step.tool for step in result.trace.steps] == [
        "resolve_device", "check_active_order", "retrieve", "answer_from_evidence",
    ]


def test_stream_final_only_serializes_post_save_visibility(catalog):
    provider = UnexpectedProvider()
    data = AgentInput(manual_id=MANUAL, query="有没有工单？", intent="lookup")
    seen = []

    def recheck_visibility(result):
        seen.append(result.repair.active_order.id)
        result.repair.active_order = None
        result.repair.availability = "restricted_order"
        return {"thread": {"version": 2}}

    events = list(agent_events(
        data, catalog, provider, provider, uuid4(), Observability(),
        cancellation=StreamCancellation(), repair=repair_context("status", "visible_order"),
        on_result=recheck_visibility,
    ))
    assert seen == ["104"]
    assert [name for name, _ in events] == ["progress", "retrieval", "final", "done"]
    assert events[0][1] == {"phase": "checking_device"}
    assert "active_order" not in events[1][1]
    output = events[2][1]
    assert output["repair"]["active_order"] is None
    assert output["repair"]["availability"] == "restricted_order"
    assert output["thread"] == {"version": 2}
