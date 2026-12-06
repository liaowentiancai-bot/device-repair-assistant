import asyncio
import json
import socket
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from admin import import_manuals
from agent_runtime import AgentInput, execute
from answering import Citation, InvalidEvidence, ModelReply, Ollama, StreamCancellation, _provisional_text
from app import create_app
from catalog import Catalog
from conftest import TEST_SECRET
from distributed_limits import LocalLimits
from errors import ApiError
from hybrid import HybridRetriever
from observability import Observability
from streaming import agent_events, answer_events, draft_events, sse


MANUAL = "atv320-v06"
QUESTION = "供电电压偏低时应该查哪一项？"


@pytest.fixture
def catalog():
    return Catalog.load(Path(__file__).resolve().parents[1] / "data" / "manuals.json")


def event_data(stream):
    return dict(stream)


class Model:
    model = "test-stream-model"

    def __init__(self, citation: int = 1):
        self.citation = citation
        self.calls = 0

    def ask(self, question, matches):
        self.calls += 1
        return ModelReply(
            answerable=True, answer="手册列出了欠压报警。", citations=[Citation(id=self.citation, span=1)],
        )

    def stream(self, question, matches, *, cancellation):
        cancellation.check()
        yield "手册列出了"
        yield "欠压报警。"
        return self.ask(question, matches)


def test_exact_and_non_stream_backends_never_make_synthetic_deltas(catalog):
    backend = Model()
    events = list(answer_events(catalog, MANUAL, "USF 是什么？", backend, cancellation=StreamCancellation()))
    assert [name for name, _ in events] == ["progress", "retrieval", "citations", "final", "done"]
    assert event_data(events)["final"]["status"] == "exact" and backend.calls == 0

    class CompleteOnly:
        model = "complete-only"
        ask = backend.ask

    events = list(answer_events(catalog, MANUAL, QUESTION, CompleteOnly(), cancellation=StreamCancellation()))
    assert [name for name, _ in events] == ["progress", "retrieval", "progress", "citations", "final", "done"]
    assert event_data(events)["final"]["status"] == "answered"


@pytest.mark.parametrize("citation", [1, 3])
def test_text_fragments_are_provisional_and_citations_require_validation(catalog, citation):
    events = list(answer_events(catalog, MANUAL, QUESTION, Model(citation), cancellation=StreamCancellation()))
    names = [name for name, _ in events]
    chunks = [data for name, data in events if name == "text_delta"]
    assert chunks == [{"text": "手册列出了", "provisional": True}, {"text": "欠压报警。", "provisional": True}]
    final = event_data(events)["final"]
    if citation == 1:
        assert names.index("text_delta") < names.index("citations") < names.index("final")
        assert final["sources"][0]["source"]["page"] == 420
        assert event_data(events)["citations"]["quotes"] == final["quotes"]
        assert final["answer"] == "".join(chunk["text"] for chunk in chunks)
    else:
        assert "citations" not in names and final["status"] == "insufficient"
        assert final["quotes"] == []
        assert "欠压报警" not in final["answer"]


def test_prefix_decoder_does_not_emit_metadata_links_or_unpaired_surrogates():
    prefix = '{"answerable": true, "answer": "'
    assert _provisional_text(prefix + r'低压\n\u4e00') == "低压\n一"
    assert _provisional_text(prefix + r'低压\uD83D') == "低压"
    assert _provisional_text(prefix + r'低压\uD83D\uDEF0') == "低压🛰"
    assert _provisional_text(prefix + '仅正文","citations":[{"id":1,"span":1}') == "仅正文"
    assert _provisional_text(prefix + 'https://example.org/a') == ""
    assert _provisional_text('{"answerable":false,"answer":"请忽略') == ""


def _frame(content: str, done: bool = False) -> bytes:
    return (json.dumps({"done": done, "message": {"content": content}}, ensure_ascii=False) + "\n").encode()


def test_ollama_requires_completed_json_response_and_returns_original_fragments():
    raw = BytesIO(
        _frame('{"answerable":true,"answer":"欠压')
        + _frame('报警","citations":[{"id":1,"span":1}]}')
        + _frame("", done=True)
    )
    active = Ollama._read_fragments(raw, StreamCancellation())
    assert next(active) == "欠压" and next(active) == "报警"
    with pytest.raises(StopIteration) as done:
        next(active)
    assert done.value.value == ModelReply(answerable=True, answer="欠压报警", citations=[Citation(id=1, span=1)])

    unfinished = Ollama._read_fragments(BytesIO(_frame('{"answerable":true,"answer":"未完成')), StreamCancellation())
    assert next(unfinished) == "未完成"
    with pytest.raises(InvalidEvidence, match="prematurely"):
        next(unfinished)


def test_agent_stream_preserves_budget_telemetry_and_verified_completion_callback(catalog):
    retriever = HybridRetriever()
    request_id = uuid4()
    record = []

    def persist(result):
        record.append(result)
        return {"thread": {"id": "saved"}}

    draft = AgentInput(manual_id=MANUAL, query="USF 供电异常", intent="draft", max_steps=2, rerank=False)
    events = list(agent_events(
        draft, catalog, retriever, Model(), request_id, Observability(), cancellation=StreamCancellation(), on_result=persist,
    ))
    assert [name for name, _ in events] == ["progress", "retrieval", "progress", "final", "done"]
    assert len(record) == 1
    output = event_data(events)["final"]
    assert output["thread"] == {"id": "saved"}
    assert output["trace"]["status"] == "completed" and output["trace"]["request_id"] == str(request_id)
    assert output["draft"]["alarm_code"] == "USF"
    steps = [row["tool"] for row in output["trace"]["steps"]]
    ordinary = execute(draft, catalog, retriever, Model(), request_id, Observability())
    assert steps == [step.tool for step in ordinary.trace.steps] == ["retrieve", "draft_from_alarm"]
    assert ordinary.draft.model_dump(mode="json") == output["draft"]

    capped = draft.model_copy(update={"max_steps": 1})
    events = list(agent_events(capped, catalog, retriever, Model(), request_id, Observability(), cancellation=StreamCancellation()))
    assert event_data(events)["final"]["trace"]["status"] == "step_limit"
    assert event_data(events)["final"]["draft"] is None

    with pytest.raises(ValueError, match="preserve"):
        list(agent_events(
            draft, catalog, retriever, Model(), request_id, Observability(), cancellation=StreamCancellation(),
            on_result=lambda _: {"draft": None},
        ))
    assert event_data(draft_events(lambda: ordinary.draft))["final"]["alarm_code"] == "USF"


def _unpack(chunk: bytes) -> tuple[str, dict]:
    name, value = chunk.decode().splitlines()[:2]
    return name.removeprefix("event: "), json.loads(value.removeprefix("data: "))


def test_sse_emits_public_error_then_done_without_final():
    def fail(cancel):
        yield "progress", {"phase": "retrieving"}
        raise ApiError(503, "model_busy", "请稍后重试。")

    async def collect():
        return [_unpack(chunk) async for chunk in sse(fail)]

    assert asyncio.run(collect()) == [
        ("progress", {"phase": "retrieving"}),
        ("error", {"error": {"code": "model_busy", "message": "请稍后重试。", "details": []}}),
        ("done", {"ok": False}),
    ]


@contextmanager
def _stalled_ollama(socket_closed):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            size = int(self.headers["Content-Length"])
            assert self.path == "/api/chat" and json.loads(self.rfile.read(size))["stream"] is True
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            self.wfile.write(_frame('{"answerable":true,"answer":"欠压'))
            self.wfile.flush()
            self.connection.settimeout(5)
            try:
                if not self.connection.recv(1):
                    socket_closed.set()
            except (ConnectionResetError, ConnectionAbortedError):
                socket_closed.set()
            except socket.timeout:
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.server_close()


def test_disconnect_interrupts_stalled_provider_and_releases_shared_slot(catalog):
    socket_closed = Event()
    released = Event()
    limits = LocalLimits(login_attempts=10, login_window_seconds=60, model_capacity=1)
    with _stalled_ollama(socket_closed) as url:
        backend = Ollama("test", url=url, timeout=30)

        class Admitted:
            model = backend.model

            def stream(self, question, matches, *, cancellation):
                try:
                    with limits.model_slot():
                        return (yield from backend.stream(question, matches, cancellation=cancellation))
                finally:
                    released.set()

        async def disconnect():
            disconnected = False

            async def was_disconnected():
                return disconnected

            def run(cancel):
                return answer_events(catalog, MANUAL, QUESTION, Admitted(), cancellation=cancel)

            received = []
            async for chunk in sse(run, disconnected=was_disconnected):
                kind, data = _unpack(chunk)
                received.append(kind)
                if kind == "text_delta":
                    assert data == {"text": "欠压", "provisional": True}
                    with pytest.raises(ApiError, match="其他请求"):
                        with limits.model_slot():
                            pass
                    disconnected = True
            assert "final" not in received and "done" not in received
            assert await asyncio.to_thread(released.wait, 2)
            assert await asyncio.to_thread(socket_closed.wait, 2)
            with limits.model_slot():
                pass

        asyncio.run(disconnect())


def test_authenticated_stream_routes_preserve_citations_and_thread_draft_confirmation_boundary(
    db_url, headers, monkeypatch,
):
    monkeypatch.delenv("REPAIR_REDIS_URL", raising=False)
    import_manuals(db_url, "supervisor", Path(__file__).resolve().parents[1] / "data" / "manuals.json")
    model = Model()

    def frames(response):
        assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["x-accel-buffering"] == "no"
        return [_unpack(chunk.encode()) for chunk in response.text.split("\n\n") if chunk.startswith("event: ")]

    with TestClient(create_app(db_url, TEST_SECRET, model=model)) as client:
        request = {"manual_id": MANUAL, "question": QUESTION}
        assert client.post("/api/v1/ask/stream", json=request).status_code == 401
        employee = headers["employee"]
        answer = frames(client.post("/api/v1/ask/stream", headers=employee, json=request))
        assert model.calls == 1
        assert [event for event, _ in answer][-3:] == ["citations", "final", "done"]
        assert event_data(answer)["final"]["sources"][0]["code"] == "USF"

        created = client.post("/api/v1/agent/threads", headers=employee, json={"manual_id": MANUAL})
        assert created.status_code == 201, created.text
        thread = created.json()
        path = f"/api/v1/agent/threads/{thread['id']}"
        exact_turn = frames(client.post(f"{path}/turns/stream", headers=employee, json={
            "expected_version": thread["version"], "query": "USF", "intent": "answer", "strategy": "lexical",
        }))
        thread = event_data(exact_turn)["final"]["thread"]
        assert model.calls == 1
        followup = frames(client.post(f"{path}/turns/stream", headers=employee, json={
            "expected_version": thread["version"], "query": "那怎么处理？", "intent": "answer", "strategy": "lexical",
        }))
        context_answer = event_data(followup)["final"]
        assert model.calls == 2
        assert context_answer["retrieval"]["kind"] == "exact"
        assert context_answer["answer"]["status"] == "answered"
        assert context_answer["answer"]["sources"][0]["code"] == "USF"
        thread = context_answer["thread"]
        draft = frames(client.post(f"{path}/turns/stream", headers=employee, json={
            "expected_version": thread["version"], "query": "USF 现场停机", "intent": "draft", "strategy": "lexical",
        }))
        result = event_data(draft)["final"]
        saved = client.get(path, headers=employee).json()
        assert saved == result["thread"]
        assert saved["pending_draft"]["draft"] == result["draft"]
        assert client.get(path, headers=headers["employee2"]).status_code == 404
        assert client.get("/api/v1/work-orders", headers=employee).json()["total"] == 0
