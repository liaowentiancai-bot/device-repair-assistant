"""Server-sent events using genuine model fragments and separately verified results."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from concurrent.futures import CancelledError as WorkerCancelled, TimeoutError as WorkerTimeout
from contextlib import suppress
from uuid import UUID

import agent_runtime
from answering import Answer, AnswerModel, StreamCancellation, StreamCancelled, answer_fragments, stream_from_retrieval
from catalog import Catalog
from errors import ApiError
from hybrid import HybridRetriever
from observability import Observability
from retrieval import resolve
from schemas import Draft


logger = logging.getLogger(__name__)
Event = tuple[str, dict]


def encode_event(event: Event) -> bytes:
    name, payload = event
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return f"event: {name}\ndata: {encoded}\n\n".encode("utf-8")


def _citations(answer: Answer | None) -> Iterator[Event]:
    if answer is not None and answer.status in {"exact", "answered"} and answer.sources:
        yield "citations", {
            "sources": [source.model_dump(mode="json") for source in answer.sources],
            "quotes": answer.quotes,
        }


def answer_events(
    catalog: Catalog, manual_id: str, question: str, model: AnswerModel | None = None, *,
    cancellation: StreamCancellation,
) -> Iterator[Event]:
    cancellation.check()
    yield "progress", {"phase": "retrieving"}
    result = resolve(catalog, manual_id, question)
    cancellation.check()
    yield "retrieval", {
        "kind": result.kind, "reason": result.reason,
        "matches": [match.model_dump(mode="json") for match in result.matches],
    }
    if result.kind == "candidates" and model is not None:
        yield "progress", {"phase": "generating"}
    cancellation.check()
    answer = yield from answer_fragments(stream_from_retrieval(
        result, manual_id, question, model, cancellation=cancellation,
    ))
    cancellation.check()
    yield from _citations(answer)
    yield "final", answer.model_dump(mode="json")
    yield "done", {"ok": True}


def draft_events(
    load_draft: Callable[[], Draft | dict], *, cancellation: StreamCancellation | None = None,
) -> Iterator[Event]:
    stop = cancellation if cancellation is not None else StreamCancellation()
    stop.check()
    yield "progress", {"phase": "drafting"}
    draft = Draft.model_validate(load_draft())
    stop.check()
    yield "final", draft.model_dump(mode="json")
    yield "done", {"ok": True}


def agent_events(
    data: agent_runtime.AgentInput, catalog: Catalog, retriever: HybridRetriever, model: AnswerModel,
    request_id: UUID, telemetry: Observability, *, cancellation: StreamCancellation,
    on_result: Callable[[agent_runtime.AgentOutput], dict | None] | None = None,
    repair: agent_runtime.RepairContext | None = None,
) -> Iterator[Event]:
    cancellation.check()
    output = yield from agent_runtime.execute_steps(
        data, catalog, retriever, model, request_id, telemetry, repair=repair,
        answer_stream=lambda result: stream_from_retrieval(
            result, data.manual_id, data.query, model, cancellation=cancellation,
        ),
    )
    cancellation.check()
    extra = (on_result(output) or {}) if on_result is not None else {}
    payload = output.model_dump(mode="json")
    if agent_runtime.AgentOutput.model_fields.keys() & extra.keys():
        raise ValueError("stream completion metadata must preserve the verified agent result")
    payload.update(extra)
    cancellation.check()
    yield from _citations(output.answer)
    yield "final", payload
    yield "done", {"ok": True}


def _failure(error: Exception) -> Event:
    if not isinstance(error, ApiError):
        logger.error("Unexpected stream failure: %s", type(error).__name__)
        error = ApiError(500, "internal_error", "服务内部错误。")
    return "error", {"error": {"code": error.code, "message": error.message, "details": error.details}}


async def sse(
    make_events: Callable[[StreamCancellation], Iterator[Event]], *,
    disconnected: Callable[[], Awaitable[bool]] | None = None,
    heartbeat_seconds: float = 8.0,
) -> AsyncIterator[bytes]:
    """Keep the producer off the event loop and cancel its active upstream read when the client leaves."""
    if heartbeat_seconds <= 0:
        raise ValueError("heartbeat_seconds must be positive")
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=2)
    cancellation = StreamCancellation()

    def send(chunk: bytes | None) -> bool:
        if cancellation.cancelled:
            return False
        operation = queue.put(chunk)
        try:
            waiting = asyncio.run_coroutine_threadsafe(operation, loop)
        except RuntimeError:
            operation.close()
            return False
        while not cancellation.cancelled:
            try:
                waiting.result(timeout=0.2)
                return True
            except WorkerTimeout:
                continue
            except WorkerCancelled:
                return False
        waiting.cancel()
        return False

    def produce() -> None:
        events = None
        try:
            cancellation.check()
            events = make_events(cancellation)
            for event in events:
                if cancellation.cancelled or not send(encode_event(event)):
                    break
        except StreamCancelled:
            pass
        except Exception as error:
            if not cancellation.cancelled:
                send(encode_event(_failure(error)))
                send(encode_event(("done", {"ok": False})))
        finally:
            try:
                close = getattr(events, "close", None)
                if callable(close):
                    close()
            except Exception as error:
                logger.error("Stream iterator cleanup failed: %s", type(error).__name__)
            finally:
                send(None)

    worker = asyncio.create_task(asyncio.to_thread(produce))
    last_write = loop.time()
    try:
        while True:
            if disconnected is not None and await disconnected():
                break
            remaining = max(0.001, heartbeat_seconds - (loop.time() - last_write))
            period = min(1.0, remaining) if disconnected is not None else remaining
            try:
                chunk = await asyncio.wait_for(queue.get(), period)
            except TimeoutError:
                if loop.time() - last_write >= heartbeat_seconds:
                    last_write = loop.time()
                    yield b": keep-alive\n\n"
                continue
            if chunk is None:
                break
            if disconnected is not None and await disconnected():
                break
            last_write = loop.time()
            yield chunk
    finally:
        cancellation.cancel()
        if not worker.done():
            worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
